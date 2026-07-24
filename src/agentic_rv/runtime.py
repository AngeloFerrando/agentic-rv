"""Ordered asynchronous runtime connecting adapters, monitors, policy, and audit."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import inspect
import itertools
import logging
import threading
import time
from collections.abc import Callable, Coroutine, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, TypeVar

from agentic_rv.errors import ProtocolError, RuntimeClosedError
from agentic_rv.models import (
    CanonicalEvent,
    CommonVerdict,
    Decision,
    EventClassification,
    LifecycleState,
    MonitorRequest,
    MonitorResponse,
    ResponseStatus,
    freeze_json,
    utc_now,
)
from agentic_rv.monitors import MonitorRegistration, coerce_monitor_result
from agentic_rv.policy import DecisionPolicy
from agentic_rv.trace import AuditWriter, NullAuditWriter

LOGGER = logging.getLogger(__name__)
T = TypeVar("T")
_STOP = object()
AdvisoryHandler = Callable[[CanonicalEvent, Decision], Any]


@dataclass(frozen=True, slots=True)
class ReplayReport:
    """Results produced by offline delivery; no live policy or adapter is invoked."""

    events: tuple[CanonicalEvent, ...]
    responses: tuple[MonitorResponse, ...]


@dataclass(slots=True)
class _Delivery:
    registration: MonitorRegistration
    event: CanonicalEvent
    request: MonitorRequest
    response_future: asyncio.Future[MonitorResponse] | None
    deadline_monotonic: float | None
    audit: bool = True


@dataclass(slots=True)
class _Invocation:
    response: MonitorResponse
    late_task: asyncio.Task[Any] | None = None
    started: float | None = None


@dataclass(frozen=True, slots=True)
class _DecisionDeadline:
    """One decision budget established before lazy runtime startup."""

    monotonic: float
    wall: datetime


class Runtime:
    """Formalism-agnostic event and decision runtime.

    One private asyncio loop owns sequencing and monitor queues. This gives sync
    callbacks and async protocol clients the same ordered pipeline without tying
    monitor state to an application's event loop.
    """

    def __init__(
        self,
        monitors: Sequence[MonitorRegistration] = (),
        *,
        policy: DecisionPolicy | None = None,
        audit_writer: AuditWriter | None = None,
        advisory_handler: AdvisoryHandler | None = None,
        shutdown_timeout_seconds: float = 5.0,
    ) -> None:
        registrations = tuple(monitors)
        identifiers = [item.monitor_id for item in registrations]
        duplicates = sorted({item for item in identifiers if identifiers.count(item) > 1})
        if duplicates:
            raise ValueError(f"duplicate monitor identifiers: {duplicates}")
        identities = [id(item.monitor) for item in registrations]
        if len(set(identities)) != len(identities):
            raise ValueError("the same stateful monitor object cannot be registered under multiple IDs")
        if shutdown_timeout_seconds <= 0:
            raise ValueError("shutdown_timeout_seconds must be positive")

        self.monitors = registrations
        self.policy = policy or DecisionPolicy()
        self.audit_writer = audit_writer or NullAuditWriter()
        self.advisory_handler = advisory_handler
        self.shutdown_timeout_seconds = shutdown_timeout_seconds

        self._state = LifecycleState.CREATED
        self._state_lock = threading.RLock()
        self._startup_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._loop_ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._start_future: concurrent.futures.Future[None] | None = None
        self._accepted: set[concurrent.futures.Future[Any]] = set()
        self._background: set[concurrent.futures.Future[Any]] = set()
        self._accepted_lock = threading.Lock()
        self._loop_thread_id: int | None = None

        # The remaining fields are owned by the private event loop.
        self._sequence_lock: asyncio.Lock | None = None
        self._queues: dict[str, asyncio.Queue[_Delivery | object]] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._next_sequence = 1
        self._seen_event_ids: set[str] = set()
        self._engine_started = False
        self._engine_closing = False
        self._monitor_attempted: set[str] = set()
        self._monitor_closed: set[str] = set()
        self._desynchronized: set[str] = set()
        self._offline_only = False
        self._replaying = False
        self._stats: dict[str, int] = {
            "events": 0,
            "decision_events": 0,
            "observation_events": 0,
            "monitor_responses": 0,
            "monitor_timeouts": 0,
            "monitor_errors": 0,
            "monitor_late_responses": 0,
            "monitor_dropped_deliveries": 0,
            "decisions": 0,
            "replayed_events": 0,
            "audit_errors": 0,
        }

    @property
    def state(self) -> LifecycleState:
        with self._state_lock:
            return self._state

    async def start(self) -> None:
        """Start monitor workers and invoke optional monitor lifecycle hooks."""

        await asyncio.to_thread(self.start_sync)

    def start_sync(self) -> None:
        """Synchronous counterpart of :meth:`start`."""

        self._assert_not_runtime_thread("start_sync")
        loop = self._ensure_loop()
        with self._startup_lock:
            with self._state_lock:
                if self._state in {LifecycleState.RUNNING, LifecycleState.DEGRADED}:
                    return
                if self._state in {LifecycleState.STOPPING, LifecycleState.STOPPED}:
                    raise RuntimeClosedError("runtime cannot be restarted after close")
                if self._start_future is None:
                    self._state = LifecycleState.STARTING
                    self._start_future = asyncio.run_coroutine_threadsafe(self._engine_start(), loop)
                future = self._start_future
            try:
                future.result()
            except BaseException:
                with self._state_lock:
                    self._state = LifecycleState.FAILED
                raise
            with self._state_lock:
                if self._state is LifecycleState.STARTING:
                    self._state = LifecycleState.RUNNING

    def publish(self, event: CanonicalEvent) -> concurrent.futures.Future[CanonicalEvent]:
        """Submit an observation without waiting for monitor execution.

        This is the normal API for synchronous framework callbacks.
        """

        self.start_sync()
        return self._submit(self._engine_observe(event), background=True)

    async def observe(self, event: CanonicalEvent) -> CanonicalEvent:
        """Assign delivery order, record, project, and enqueue an observation."""

        await self.start()
        return await self._await_submission(self._engine_observe(event))

    def observe_sync(self, event: CanonicalEvent) -> CanonicalEvent:
        """Blocking observation API for synchronous integrations."""

        self._assert_not_runtime_thread("observe_sync")
        self.start_sync()
        return self._submit(self._engine_observe(event)).result()

    async def decide(self, event: CanonicalEvent) -> Decision:
        """Hold a decision event until synchronous monitor arbitration finishes."""

        deadline = _decision_deadline(event)
        await self.start()
        return await self._await_submission(self._engine_decide(event, deadline))

    def decide_sync(self, event: CanonicalEvent) -> Decision:
        """Blocking decision API for synchronous tool boundaries."""

        self._assert_not_runtime_thread("decide_sync")
        deadline = _decision_deadline(event)
        self.start_sync()
        return self._submit(self._engine_decide(event, deadline)).result()

    async def flush(self) -> None:
        """Wait until all submitted events and monitor queues are drained."""

        await asyncio.to_thread(self._wait_accepted)
        if self.state in {LifecycleState.RUNNING, LifecycleState.DEGRADED}:
            await self._await_submission(self._engine_flush(), track=False)

    def flush_sync(self) -> None:
        """Blocking counterpart of :meth:`flush`."""

        self._assert_not_runtime_thread("flush_sync")
        self._wait_accepted()
        if self.state in {LifecycleState.RUNNING, LifecycleState.DEGRADED}:
            self._submit(self._engine_flush(), track=False).result()

    async def reset_monitors(self) -> None:
        """Drain deliveries and invoke optional ``reset`` hooks."""

        await self.start()
        await self._await_submission(self._engine_reset_monitors())

    async def replay(
        self,
        events: Iterable[CanonicalEvent],
        *,
        reset: bool = True,
    ) -> ReplayReport:
        """Replay events offline through the same observation functions.

        Decision events are delivered as monitor inputs but never enter policy and
        never invoke a live adapter.
        """

        await self.start()
        materialized = tuple(events)
        return await self._await_submission(self._engine_replay(materialized, reset=reset))

    async def stats(self) -> Mapping[str, int]:
        """Return a consistent snapshot of evaluation counters."""

        await self.start()
        return await self._await_submission(self._engine_stats(), track=False)

    def stats_sync(self) -> Mapping[str, int]:
        self.start_sync()
        self._assert_not_runtime_thread("stats_sync")
        return self._submit(self._engine_stats(), track=False).result()

    async def close(self) -> None:
        """Flush, close monitors and audit output, and stop the private loop."""

        await asyncio.to_thread(self.close_sync)

    def close_sync(self) -> None:
        """Blocking, idempotent runtime shutdown."""

        self._assert_not_runtime_thread("close_sync")
        with self._close_lock:
            with self._state_lock:
                if self._state is LifecycleState.STOPPED:
                    return
                if self._state is LifecycleState.CREATED and self._thread is None:
                    try:
                        audit_error = self._audit_call("close")
                    finally:
                        self._state = LifecycleState.STOPPED
                    if audit_error is not None:
                        raise audit_error
                    return
                prior_state = self._state
            if prior_state in {LifecycleState.CREATED, LifecycleState.STARTING}:
                with contextlib.suppress(Exception):
                    self.start_sync()
            with self._state_lock:
                self._state = LifecycleState.STOPPING
            submission_error: Exception | None = None
            try:
                self._wait_accepted()
            except Exception as exc:
                submission_error = exc
            loop = self._require_loop()
            close_error: Exception | None = None
            try:
                asyncio.run_coroutine_threadsafe(self._engine_close(), loop).result(
                    timeout=self.shutdown_timeout_seconds + 2
                )
            except Exception as exc:
                close_error = exc
            finally:
                loop.call_soon_threadsafe(loop.stop)
                thread = self._thread
                if thread is not None and thread is not threading.current_thread():
                    thread.join(timeout=self.shutdown_timeout_seconds + 2)
                with self._state_lock:
                    self._state = LifecycleState.STOPPED
            errors = [error for error in (submission_error, close_error) if error is not None]
            if len(errors) == 1:
                raise errors[0]
            if errors:
                raise ExceptionGroup("runtime submission and shutdown errors", errors)

    async def __aenter__(self) -> Runtime:
        await self.start()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    def __enter__(self) -> Runtime:
        self.start_sync()
        return self

    def __exit__(self, *_: Any) -> None:
        self.close_sync()

    # Thread and submission plumbing.

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._state_lock:
            if self._state in {LifecycleState.STOPPING, LifecycleState.STOPPED}:
                raise RuntimeClosedError("runtime is closed")
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._loop_main,
                    name="agentic-rv-runtime",
                    daemon=True,
                )
                self._thread.start()
        if not self._loop_ready.wait(timeout=10):
            raise RuntimeError("timed out starting runtime event loop")
        return self._require_loop()

    def _loop_main(self) -> None:
        self._loop_thread_id = threading.get_ident()
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._loop_ready.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    def _require_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None:
            raise RuntimeError("runtime event loop is unavailable")
        return self._loop

    def _submit(
        self,
        coroutine: Coroutine[Any, Any, T],
        *,
        track: bool = True,
        background: bool = False,
    ) -> concurrent.futures.Future[T]:
        with self._state_lock:
            if track and self._state not in {
                LifecycleState.RUNNING,
                LifecycleState.DEGRADED,
            }:
                coroutine.close()
                raise RuntimeClosedError(f"runtime is not accepting submissions in state {self._state.value}")
            future = asyncio.run_coroutine_threadsafe(coroutine, self._require_loop())
            if track:
                with self._accepted_lock:
                    self._accepted.add(future)
                    if background:
                        self._background.add(future)
                future.add_done_callback(self._accepted_done)
            return future

    async def _await_submission(
        self,
        coroutine: Coroutine[Any, Any, T],
        *,
        track: bool = True,
    ) -> T:
        future = self._submit(coroutine, track=track)
        return await asyncio.shield(asyncio.wrap_future(future))

    def _accepted_done(self, future: concurrent.futures.Future[Any]) -> None:
        with self._accepted_lock:
            self._accepted.discard(future)
            background = future in self._background
            self._background.discard(future)
        if background:
            try:
                future.result()
            except BaseException:
                LOGGER.exception("background observation delivery failed")
                with self._state_lock:
                    if self._state is LifecycleState.RUNNING:
                        self._state = LifecycleState.DEGRADED

    def _wait_accepted(self) -> None:
        while True:
            with self._accepted_lock:
                pending = tuple(self._accepted)
            if not pending:
                return
            concurrent.futures.wait(pending)
            for future in pending:
                try:
                    future.result()
                except concurrent.futures.CancelledError:
                    continue

    def _assert_not_runtime_thread(self, operation: str) -> None:
        if self._loop_thread_id == threading.get_ident():
            raise RuntimeError(f"{operation} cannot run on the runtime loop; use the async API")

    # Private-loop engine.

    async def _engine_start(self) -> None:
        if self._engine_started:
            return
        self._sequence_lock = asyncio.Lock()
        attempted: list[MonitorRegistration] = []
        try:
            for registration in self.monitors:
                queue: asyncio.Queue[_Delivery | object] = asyncio.Queue(maxsize=registration.queue_size)
                self._queues[registration.monitor_id] = queue
                self._workers[registration.monitor_id] = asyncio.create_task(
                    self._monitor_worker(registration, queue),
                    name=f"agentic-rv-monitor-{registration.monitor_id}",
                )
                attempted.append(registration)
                self._monitor_attempted.add(registration.monitor_id)
                await _invoke_lifecycle(registration.monitor, "start")
        except BaseException:
            for registration in reversed(attempted):
                await _invoke_lifecycle(registration.monitor, "close", suppress=True)
                self._monitor_closed.add(registration.monitor_id)
            for worker in self._workers.values():
                worker.cancel()
            await asyncio.gather(*self._workers.values(), return_exceptions=True)
            self._queues.clear()
            self._workers.clear()
            raise
        self._engine_started = True

    async def _engine_observe(self, event: CanonicalEvent) -> CanonicalEvent:
        if self._offline_only or self._replaying:
            raise ProtocolError("offline replay runtimes do not accept live observations")
        if event.classification is not EventClassification.OBSERVATION:
            raise ProtocolError("observe() accepts observation events only")
        sequenced, _, _ = await self._ingest(event, await_responses=False, offline=False, record=True)
        return sequenced

    async def _engine_decide(
        self,
        event: CanonicalEvent,
        deadline: _DecisionDeadline | None,
    ) -> Decision:
        if self._offline_only or self._replaying:
            raise ProtocolError("offline replay runtimes do not accept live decisions")
        if event.classification is not EventClassification.DECISION or event.decision is None:
            raise ProtocolError("decide() requires a decision event")
        if deadline is None:
            raise ProtocolError("decide() requires decision deadline metadata")
        sequenced, responses, deadline_exceeded = await self._ingest(
            event,
            await_responses=True,
            offline=False,
            record=True,
            decision_deadline=deadline,
        )
        deadline_exceeded = deadline_exceeded or time.monotonic() >= deadline.monotonic
        decision = self.policy.select(
            sequenced,
            responses,
            deadline_exceeded=deadline_exceeded,
        )
        # A user replacement validator is allowed to be synchronous. If it
        # consumes the remaining budget, discard its permissive result and
        # select the deployment's explicit deadline fallback instead.
        if not decision.deadline_exceeded and time.monotonic() >= deadline.monotonic:
            decision = self.policy.select(
                sequenced,
                responses,
                deadline_exceeded=True,
            )
        self._audit_call("write_decision", decision)
        self._stats["decisions"] += 1
        return decision

    async def _ingest(
        self,
        event: CanonicalEvent,
        *,
        await_responses: bool,
        offline: bool,
        record: bool,
        preserve_sequence: bool = False,
        track_event_id: bool = True,
        decision_deadline: _DecisionDeadline | None = None,
    ) -> tuple[CanonicalEvent, tuple[MonitorResponse, ...], bool]:
        if self._engine_closing:
            raise RuntimeClosedError("runtime engine is closing")
        lock = self._sequence_lock
        if lock is None:
            raise RuntimeError("runtime engine has not started")

        loop = asyncio.get_running_loop()
        direct_responses: list[MonitorResponse] = []
        future_pairs: list[tuple[MonitorRegistration, asyncio.Future[MonitorResponse]]] = []
        if event.classification is EventClassification.DECISION and event.decision:
            if decision_deadline is None:
                overall_deadline = loop.time() + event.decision.deadline_ms / 1000
                decision_deadline_at = utc_now() + timedelta(milliseconds=event.decision.deadline_ms)
            else:
                remaining = max(0.0, decision_deadline.monotonic - time.monotonic())
                overall_deadline = loop.time() + remaining
                decision_deadline_at = decision_deadline.wall
        else:
            overall_deadline = None
            decision_deadline_at = None

        async with lock:
            if track_event_id:
                if event.event_id in self._seen_event_ids:
                    raise ProtocolError(f"duplicate event identifier: {event.event_id}")
                self._seen_event_ids.add(event.event_id)

            if preserve_sequence and event.sequence is not None:
                sequenced = event
            else:
                sequenced = event.with_sequence(self._next_sequence)
                self._next_sequence += 1

            if record:
                self._audit_call("write_event", sequenced)
                self._stats["events"] += 1
                counter = (
                    "decision_events"
                    if sequenced.classification is EventClassification.DECISION
                    else "observation_events"
                )
                self._stats[counter] += 1

            for registration in self.monitors:
                if not registration.matches(sequenced.kind):
                    continue
                needs_response = offline or (await_responses and registration.mode.value == "synchronous")
                if not offline and registration.monitor_id in self._desynchronized:
                    response = MonitorResponse(
                        event_id=sequenced.event_id,
                        monitor_id=registration.monitor_id,
                        status=ResponseStatus.ERROR,
                        verdict=CommonVerdict.ERROR,
                        diagnostics={
                            "error": "monitor is desynchronized after a delivery gap",
                            "stage": "dispatch",
                            "recovery": "reset or replay the monitor before enforcement",
                        },
                        mandatory=registration.mandatory,
                        priority=registration.priority,
                        allowed_reactions=registration.allowed_reactions,
                    )
                    if record:
                        self._audit_call("write_response", response)
                        self._count_response(response)
                    if needs_response:
                        direct_responses.append(response)
                    continue
                try:
                    view = registration.projection(sequenced)
                    if view is None:
                        continue
                    request_trace_id = _projected_trace_id(view)
                    observation = registration.abstraction(view)
                    if observation is None:
                        continue
                    frozen_observation = freeze_json(observation)
                except BaseException as exc:
                    response = self._error_response(registration, sequenced, exc, "observation_function")
                    if record:
                        self._audit_call("write_response", response)
                        self._count_response(response)
                    if offline or (await_responses and registration.mode.value == "synchronous"):
                        direct_responses.append(response)
                    continue

                response_future = loop.create_future() if needs_response else None
                registration_deadline = (
                    loop.time() + registration.deadline_ms / 1000
                    if registration.deadline_ms is not None
                    else None
                )
                request = MonitorRequest(
                    monitor_id=registration.monitor_id,
                    event_id=sequenced.event_id,
                    sequence=sequenced.sequence or 0,
                    trace_id=request_trace_id,
                    decision=sequenced.classification is EventClassification.DECISION,
                    offline=offline,
                    deadline_at=decision_deadline_at,
                    observation=frozen_observation,
                )
                delivery = _Delivery(
                    registration=registration,
                    event=sequenced,
                    request=request,
                    response_future=response_future,
                    deadline_monotonic=registration_deadline,
                    audit=record,
                )
                try:
                    self._queues[registration.monitor_id].put_nowait(delivery)
                except asyncio.QueueFull:
                    self._desynchronized.add(registration.monitor_id)
                    self._stats["monitor_dropped_deliveries"] += 1
                    status = (
                        ResponseStatus.TIMEOUT
                        if overall_deadline is not None and loop.time() >= overall_deadline
                        else ResponseStatus.ERROR
                    )
                    response = MonitorResponse(
                        event_id=sequenced.event_id,
                        monitor_id=registration.monitor_id,
                        status=status,
                        verdict=CommonVerdict.ERROR,
                        diagnostics={
                            "error": "monitor delivery queue is full",
                            "stage": "dispatch",
                        },
                        mandatory=registration.mandatory,
                        priority=registration.priority,
                        allowed_reactions=registration.allowed_reactions,
                    )
                    if record:
                        self._audit_call("write_response", response)
                        self._count_response(response)
                    if needs_response:
                        direct_responses.append(response)
                else:
                    if response_future is not None:
                        future_pairs.append((registration, response_future))

        if not await_responses and not offline:
            return sequenced, tuple(direct_responses), False

        collected, deadline_exceeded = await self._collect_responses(
            sequenced,
            future_pairs,
            overall_deadline=overall_deadline if await_responses else None,
        )
        return sequenced, tuple((*direct_responses, *collected)), deadline_exceeded

    async def _collect_responses(
        self,
        event: CanonicalEvent,
        pairs: Sequence[tuple[MonitorRegistration, asyncio.Future[MonitorResponse]]],
        *,
        overall_deadline: float | None,
    ) -> tuple[tuple[MonitorResponse, ...], bool]:
        if not pairs:
            return (
                (),
                overall_deadline is not None and asyncio.get_running_loop().time() >= overall_deadline,
            )
        futures = [future for _, future in pairs]
        if overall_deadline is None:
            done, pending = await asyncio.wait(futures)
        else:
            timeout = max(0.0, overall_deadline - asyncio.get_running_loop().time())
            done, pending = await asyncio.wait(futures, timeout=timeout)

        responses = [future.result() for future in done if not future.cancelled()]
        deadline_exceeded = bool(pending)
        for registration, future in pairs:
            if future not in pending:
                continue
            future.cancel()
            response = MonitorResponse(
                event_id=event.event_id,
                monitor_id=registration.monitor_id,
                status=ResponseStatus.TIMEOUT,
                verdict=CommonVerdict.ERROR,
                diagnostics={"error": "overall decision deadline expired"},
                mandatory=registration.mandatory,
                priority=registration.priority,
                allowed_reactions=registration.allowed_reactions,
            )
            self._audit_call("write_response", response)
            self._count_response(response)
            responses.append(response)
        responses.sort(key=lambda item: item.monitor_id)
        if overall_deadline is not None and asyncio.get_running_loop().time() >= overall_deadline:
            deadline_exceeded = True
        return tuple(responses), deadline_exceeded

    async def _monitor_worker(
        self,
        registration: MonitorRegistration,
        queue: asyncio.Queue[_Delivery | object],
    ) -> None:
        while True:
            item = await queue.get()
            try:
                if item is _STOP:
                    return
                if not isinstance(item, _Delivery):
                    raise RuntimeError("invalid monitor queue item")
                invocation = await self._invoke_monitor(item)
                response = invocation.response
                future = item.response_future
                if future is not None and future.done():
                    response = replace(response, late=True)
                if item.audit:
                    self._audit_call("write_response", response)
                    self._count_response(response)
                if future is not None and not future.done():
                    future.set_result(response)
                if item.audit and (
                    item.event.classification is EventClassification.OBSERVATION
                    or future is None
                    or response.late
                ):
                    await self._route_advisory(item, response)
                if invocation.late_task is not None:
                    await self._audit_late_completion(
                        item,
                        invocation.late_task,
                        invocation.started or time.perf_counter(),
                    )
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                LOGGER.exception("monitor worker %s failed", registration.monitor_id)
                with self._state_lock:
                    if self._state is LifecycleState.RUNNING:
                        self._state = LifecycleState.DEGRADED
                if isinstance(item, _Delivery):
                    response = self._error_response(
                        registration,
                        _event_stub(item.request),
                        exc,
                        "worker",
                    )
                    if item.audit:
                        self._audit_call("write_response", response)
                        self._count_response(response)
                    if item.response_future is not None and not item.response_future.done():
                        item.response_future.set_result(response)
            finally:
                queue.task_done()

    async def _invoke_monitor(self, delivery: _Delivery) -> _Invocation:
        registration = delivery.registration
        started = time.perf_counter()
        task = asyncio.create_task(_invoke_evaluate(registration.monitor, delivery.request))
        try:
            if delivery.deadline_monotonic is not None:
                remaining = delivery.deadline_monotonic - asyncio.get_running_loop().time()
                if remaining <= 0:
                    task.cancel()
                    return _Invocation(
                        MonitorResponse(
                            event_id=delivery.request.event_id,
                            monitor_id=registration.monitor_id,
                            status=ResponseStatus.TIMEOUT,
                            verdict=CommonVerdict.ERROR,
                            diagnostics={"error": "monitor deadline expired before dispatch"},
                            mandatory=registration.mandatory,
                            priority=registration.priority,
                            allowed_reactions=registration.allowed_reactions,
                            latency_ms=(time.perf_counter() - started) * 1000,
                        )
                    )
                raw = await asyncio.wait_for(
                    asyncio.shield(task),
                    timeout=remaining,
                )
            else:
                raw = await task
            return _Invocation(self._returned_response(delivery, raw, started))
        except TimeoutError as exc:
            return _Invocation(
                MonitorResponse(
                    event_id=delivery.request.event_id,
                    monitor_id=registration.monitor_id,
                    status=ResponseStatus.TIMEOUT,
                    verdict=CommonVerdict.ERROR,
                    diagnostics={"error": str(exc) or "monitor deadline expired"},
                    mandatory=registration.mandatory,
                    priority=registration.priority,
                    allowed_reactions=registration.allowed_reactions,
                    latency_ms=(time.perf_counter() - started) * 1000,
                ),
                late_task=task,
                started=started,
            )
        except BaseException as exc:
            return _Invocation(
                MonitorResponse(
                    event_id=delivery.request.event_id,
                    monitor_id=registration.monitor_id,
                    status=ResponseStatus.ERROR,
                    verdict=CommonVerdict.ERROR,
                    diagnostics={"error": str(exc), "error_type": type(exc).__name__},
                    mandatory=registration.mandatory,
                    priority=registration.priority,
                    allowed_reactions=registration.allowed_reactions,
                    latency_ms=(time.perf_counter() - started) * 1000,
                )
            )

    def _returned_response(
        self,
        delivery: _Delivery,
        raw: Any,
        started: float,
        *,
        late: bool = False,
    ) -> MonitorResponse:
        registration = delivery.registration
        result = coerce_monitor_result(raw)
        latency = (time.perf_counter() - started) * 1000
        if result is None:
            return MonitorResponse(
                event_id=delivery.request.event_id,
                monitor_id=registration.monitor_id,
                status=ResponseStatus.NO_VERDICT,
                verdict=CommonVerdict.INCONCLUSIVE,
                diagnostics={"reason": "monitor returned no verdict"},
                mandatory=registration.mandatory,
                priority=registration.priority,
                allowed_reactions=registration.allowed_reactions,
                latency_ms=latency,
                late=late,
            )
        normalized = registration.normalizer(result.verdict)
        if not isinstance(normalized, CommonVerdict):
            normalized = CommonVerdict(str(normalized))
        return MonitorResponse(
            event_id=delivery.request.event_id,
            monitor_id=registration.monitor_id,
            status=ResponseStatus.RETURNED,
            verdict=normalized,
            native_verdict=result.verdict,
            diagnostics=result.diagnostics,
            replacement=result.replacement,
            final=result.final,
            mandatory=registration.mandatory,
            priority=registration.priority,
            allowed_reactions=registration.allowed_reactions,
            latency_ms=latency,
            late=late,
        )

    async def _audit_late_completion(
        self,
        delivery: _Delivery,
        task: asyncio.Task[Any],
        started: float,
    ) -> None:
        try:
            raw = await task
            response = self._returned_response(delivery, raw, started, late=True)
        except asyncio.CancelledError:
            return
        except BaseException as exc:
            response = MonitorResponse(
                event_id=delivery.request.event_id,
                monitor_id=delivery.registration.monitor_id,
                status=ResponseStatus.ERROR,
                verdict=CommonVerdict.ERROR,
                diagnostics={
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "stage": "late_completion",
                },
                mandatory=delivery.registration.mandatory,
                priority=delivery.registration.priority,
                allowed_reactions=delivery.registration.allowed_reactions,
                late=True,
            )
        if delivery.audit:
            self._audit_call("write_response", response)
            self._count_response(response)
            await self._route_advisory(delivery, response)

    async def _route_advisory(
        self,
        delivery: _Delivery,
        response: MonitorResponse,
    ) -> None:
        try:
            decision = self.policy.select_advisory(delivery.event, response)
        except Exception:
            LOGGER.exception(
                "post-hoc policy selection failed for event %s",
                delivery.event.event_id,
            )
            self._mark_degraded()
            return
        if decision is None:
            return

        self._audit_call("write_decision", decision)
        self._stats["decisions"] += 1

        handler = self.advisory_handler
        if handler is None:
            return
        try:
            if inspect.iscoroutinefunction(handler):
                result = handler(delivery.event, decision)
            else:
                result = await _run_sync_daemon(
                    handler,
                    delivery.event,
                    decision,
                )
            if inspect.isawaitable(result):
                await result
        except Exception:
            LOGGER.exception(
                "post-hoc advisory handler failed for event %s",
                delivery.event.event_id,
            )
            self._mark_degraded()

    def _error_response(
        self,
        registration: MonitorRegistration,
        event: CanonicalEvent,
        error: BaseException,
        stage: str,
    ) -> MonitorResponse:
        return MonitorResponse(
            event_id=event.event_id,
            monitor_id=registration.monitor_id,
            status=ResponseStatus.ERROR,
            verdict=CommonVerdict.ERROR,
            diagnostics={
                "error": str(error),
                "error_type": type(error).__name__,
                "stage": stage,
            },
            mandatory=registration.mandatory,
            priority=registration.priority,
            allowed_reactions=registration.allowed_reactions,
        )

    def _count_response(self, response: MonitorResponse) -> None:
        self._stats["monitor_responses"] += 1
        if response.status is ResponseStatus.TIMEOUT:
            self._stats["monitor_timeouts"] += 1
        if response.status is ResponseStatus.ERROR:
            self._stats["monitor_errors"] += 1
        if response.late:
            self._stats["monitor_late_responses"] += 1

    def _audit_call(self, operation: str, *args: Any) -> Exception | None:
        """Invoke the audit sink without letting a write failure break delivery."""

        try:
            method = getattr(self.audit_writer, operation)
            method(*args)
        except Exception as exc:
            self._stats["audit_errors"] += 1
            self._mark_degraded()
            LOGGER.exception("audit writer %s failed", operation)
            return exc
        return None

    def _mark_degraded(self) -> None:
        with self._state_lock:
            if self._state is LifecycleState.RUNNING:
                self._state = LifecycleState.DEGRADED

    async def _engine_flush(self) -> None:
        await self._engine_drain()
        audit_error = self._audit_call("flush")
        if audit_error is not None:
            raise audit_error

    async def _engine_drain(self) -> None:
        await asyncio.gather(*(queue.join() for queue in self._queues.values()))

    async def _engine_reset_monitors(self) -> None:
        await self._engine_flush()
        for registration in self.monitors:
            await _invoke_lifecycle(registration.monitor, "reset")
        self._desynchronized.clear()

    async def _engine_replay(
        self,
        events: Sequence[CanonicalEvent],
        *,
        reset: bool,
    ) -> ReplayReport:
        if self._stats["events"] or self._stats["replayed_events"] or self._offline_only:
            raise ProtocolError("replay requires a fresh runtime and can run only once")
        sequences = [event.sequence for event in events]
        if any(sequence is None for sequence in sequences):
            raise ProtocolError("every replay event must have a canonical sequence")
        numeric = [int(sequence) for sequence in sequences if sequence is not None]
        if any(current <= previous for previous, current in itertools.pairwise(numeric)):
            raise ProtocolError("replay event sequences must be strictly increasing")
        identifiers = [event.event_id for event in events]
        if len(set(identifiers)) != len(identifiers):
            raise ProtocolError("replay event identifiers must be unique")
        self._replaying = True
        responses: list[MonitorResponse] = []
        replayed: list[CanonicalEvent] = []
        try:
            if reset:
                await self._engine_reset_monitors()
            for event in events:
                sequenced, event_responses, _ = await self._ingest(
                    event,
                    await_responses=False,
                    offline=True,
                    record=False,
                    preserve_sequence=True,
                    track_event_id=False,
                )
                replayed.append(sequenced)
                responses.extend(event_responses)
                self._stats["replayed_events"] += 1
        finally:
            self._replaying = False
            self._offline_only = True
        return ReplayReport(events=tuple(replayed), responses=tuple(responses))

    async def _engine_stats(self) -> Mapping[str, int]:
        return dict(self._stats)

    async def _engine_close(self) -> None:
        if self._engine_closing:
            return
        self._engine_closing = True
        errors: list[Exception] = []
        try:
            flushed = False
            if self._engine_started:
                try:
                    await asyncio.wait_for(
                        self._engine_drain(),
                        timeout=self.shutdown_timeout_seconds,
                    )
                    flushed = True
                except TimeoutError:
                    errors.append(TimeoutError("monitor queues did not drain before shutdown timeout"))
                except Exception as exc:
                    errors.append(exc)
                if flushed:
                    audit_error = self._audit_call("flush")
                    if audit_error is not None:
                        errors.append(audit_error)
            if flushed:
                for queue in self._queues.values():
                    try:
                        queue.put_nowait(_STOP)
                    except asyncio.QueueFull:
                        flushed = False
                        break
            if not flushed:
                for worker in self._workers.values():
                    worker.cancel()
            try:
                results = await asyncio.wait_for(
                    asyncio.gather(*self._workers.values(), return_exceptions=True),
                    timeout=self.shutdown_timeout_seconds,
                )
                errors.extend(item for item in results if isinstance(item, Exception))
            except TimeoutError:
                for worker in self._workers.values():
                    worker.cancel()
                await asyncio.gather(*self._workers.values(), return_exceptions=True)
                errors.append(TimeoutError("monitor workers did not stop before shutdown timeout"))
            for registration in reversed(self.monitors):
                if (
                    registration.monitor_id not in self._monitor_attempted
                    or registration.monitor_id in self._monitor_closed
                ):
                    continue
                try:
                    await asyncio.wait_for(
                        _invoke_lifecycle(registration.monitor, "close"),
                        timeout=self.shutdown_timeout_seconds,
                    )
                    self._monitor_closed.add(registration.monitor_id)
                except Exception as exc:
                    errors.append(exc)
            audit_error = self._audit_call("close")
            if audit_error is not None:
                errors.append(audit_error)
        finally:
            self._workers.clear()
            self._queues.clear()
            self._engine_started = False
        if errors:
            raise ExceptionGroup("errors while closing agentic-rv runtime", errors)


async def _invoke_evaluate(monitor: Any, request: MonitorRequest) -> Any:
    method = getattr(monitor, "evaluate", monitor)
    if not callable(method):
        raise ProtocolError(f"monitor {monitor!r} has no callable evaluate operation")
    if inspect.iscoroutinefunction(method):
        return await method(request)
    result = await _run_sync_daemon(method, request)
    if inspect.isawaitable(result):
        return await result
    return result


def _decision_deadline(event: CanonicalEvent) -> _DecisionDeadline | None:
    """Capture a decision budget before any lazy-start work can consume it."""

    if event.classification is not EventClassification.DECISION or event.decision is None:
        return None
    seconds = event.decision.deadline_ms / 1000
    return _DecisionDeadline(
        monotonic=time.monotonic() + seconds,
        wall=utc_now() + timedelta(seconds=seconds),
    )


def _projected_trace_id(view: Mapping[str, Any]) -> str | None:
    """Copy trace identity into the request envelope only when authorized."""

    scope = view.get("scope")
    if not isinstance(scope, Mapping):
        return None
    trace_id = scope.get("trace_id")
    return trace_id if isinstance(trace_id, str) else None


async def _invoke_lifecycle(
    monitor: Any,
    method_name: str,
    *,
    suppress: bool = False,
) -> None:
    method = getattr(monitor, method_name, None)
    if not callable(method):
        return
    try:
        if inspect.iscoroutinefunction(method):
            await method()
        else:
            result = await _run_sync_daemon(method)
            if inspect.isawaitable(result):
                await result
    except BaseException:
        if not suppress:
            raise


async def _run_sync_daemon(function: Callable[..., Any], *args: Any) -> Any:
    """Run untrusted synchronous plugin code without a process-blocking worker."""

    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()

    def run() -> None:
        try:
            result = function(*args)
        except BaseException as exc:
            try:
                loop.call_soon_threadsafe(_settle_future, future, None, exc)
            except RuntimeError:
                return
        else:
            try:
                loop.call_soon_threadsafe(_settle_future, future, result, None)
            except RuntimeError:
                return

    threading.Thread(
        target=run,
        name="agentic-rv-plugin-call",
        daemon=True,
    ).start()
    return await future


def _settle_future(
    future: asyncio.Future[Any],
    result: Any,
    error: BaseException | None,
) -> None:
    if future.done():
        return
    if error is not None:
        future.set_exception(error)
    else:
        future.set_result(result)


def _event_stub(request: MonitorRequest) -> CanonicalEvent:
    """Create only the identity needed by a worker-level error response."""

    from agentic_rv.models import EventSource

    return CanonicalEvent.create(
        source=EventSource("runtime", "runtime"),
        kind="runtime.monitor.delivery",
        phase="error",
    ).__class__(
        source=EventSource("runtime", "runtime"),
        kind="runtime.monitor.delivery",
        phase="error",
        event_id=request.event_id,
    )
