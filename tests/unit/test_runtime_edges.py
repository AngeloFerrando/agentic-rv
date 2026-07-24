from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from dataclasses import replace
from typing import Any

import pytest

from agentic_rv.errors import ProtocolError, RuntimeClosedError
from agentic_rv.models import (
    CanonicalEvent,
    FailureMode,
    LifecycleState,
    MonitorResult,
    Reaction,
    ResponseStatus,
    Scope,
    canonical_json,
)
from agentic_rv.monitors import MappingNormalizer, MonitorRegistration
from agentic_rv.policy import DecisionPolicy, PolicyConfig
from agentic_rv.projection import FieldProjection
from agentic_rv.runtime import Runtime
from agentic_rv.trace import MemoryAuditWriter
from tests.conftest import decision_event
from tests.unit.test_runtime import observation


def _registration(
    monitor: Any,
    *,
    monitor_id: str = "monitor",
    **changes: object,
) -> MonitorRegistration:
    values: dict[str, object] = {
        "monitor_id": monitor_id,
        "monitor": monitor,
        "subscriptions": ("test.*",),
        "normalizer": MappingNormalizer.from_mapping({"ok": "permit", "bad": "reject"}),
    }
    values.update(changes)
    return MonitorRegistration(**values)  # type: ignore[arg-type]


class SelectiveFailingAudit(MemoryAuditWriter):
    """Audit sink that fails selected operations a fixed number of times.

    A negative failure count means that the operation always fails.
    """

    def __init__(self, failures: dict[str, int]) -> None:
        super().__init__()
        self.failures = dict(failures)
        self.attempts = {
            "write_event": 0,
            "write_response": 0,
            "write_decision": 0,
            "flush": 0,
            "close": 0,
        }

    def _before(self, operation: str) -> None:
        self.attempts[operation] += 1
        remaining = self.failures.get(operation, 0)
        if remaining == 0:
            return
        if remaining > 0:
            self.failures[operation] = remaining - 1
        raise OSError(f"{operation} failed")

    def write_event(self, event: Any) -> None:
        self._before("write_event")
        super().write_event(event)

    def write_response(self, response: Any) -> None:
        self._before("write_response")
        super().write_response(response)

    def write_decision(self, decision: Any) -> None:
        self._before("write_decision")
        super().write_decision(decision)

    def flush(self) -> None:
        self._before("flush")
        super().flush()

    def close(self) -> None:
        self._before("close")
        super().close()


def test_runtime_constructor_rejects_duplicate_ids_objects_and_timeout() -> None:
    def monitor(request: Any) -> str:
        return "ok"

    with pytest.raises(ValueError, match="duplicate monitor identifiers"):
        Runtime(
            [
                _registration(monitor, monitor_id="same"),
                _registration(lambda request: "ok", monitor_id="same"),
            ]
        )
    with pytest.raises(ValueError, match="same stateful monitor object"):
        Runtime(
            [
                _registration(monitor, monitor_id="one"),
                _registration(monitor, monitor_id="two"),
            ]
        )
    with pytest.raises(ValueError, match="shutdown_timeout_seconds"):
        Runtime(shutdown_timeout_seconds=0)


@pytest.mark.parametrize(
    ("failure_mode", "expected"),
    [
        (FailureMode.CLOSED, Reaction.BLOCK),
        (FailureMode.OPEN, Reaction.ALLOW),
        (FailureMode.OBSERVE_ONLY, Reaction.LOG),
    ],
)
def test_first_decision_startup_time_consumes_deadline_budget(
    failure_mode: FailureMode,
    expected: Reaction,
) -> None:
    class SlowStartMonitor:
        def start(self) -> None:
            time.sleep(0.03)

        def evaluate(self, request: Any) -> str:
            return "ok"

    runtime = Runtime(
        [_registration(SlowStartMonitor())],
        policy=DecisionPolicy(PolicyConfig(failure_mode=failure_mode)),
    )
    try:
        decision = runtime.decide_sync(decision_event(deadline_ms=2))
    finally:
        runtime.close_sync()

    assert decision.deadline_exceeded
    assert decision.reaction is expected
    assert "deadline expired" in decision.reason


def test_replacement_validation_cannot_authorize_after_deadline() -> None:
    def monitor(request: Any) -> MonitorResult:
        return MonitorResult("bad", replacement={"tool": "safe"})

    def slow_validator(event: CanonicalEvent, replacement: object) -> object:
        time.sleep(0.03)
        return replacement

    policy = DecisionPolicy(
        PolicyConfig(
            optional_reject_reaction=Reaction.REPLACE,
            allow_replacement_proposals=True,
        ),
        replacement_validator=slow_validator,
    )
    runtime = Runtime(
        [
            _registration(
                monitor,
                allowed_reactions=frozenset({Reaction.REPLACE, Reaction.BLOCK, Reaction.LOG}),
                mandatory=False,
            )
        ],
        policy=policy,
    )
    event = decision_event(
        deadline_ms=10,
        supported=frozenset(
            {
                Reaction.ALLOW,
                Reaction.LOG,
                Reaction.BLOCK,
                Reaction.REPLACE,
            }
        ),
    )
    try:
        decision = runtime.decide_sync(event)
    finally:
        runtime.close_sync()

    assert decision.deadline_exceeded
    assert decision.reaction is Reaction.BLOCK
    assert decision.replacement is None


def test_policy_and_replacement_validation_receive_the_sequenced_event() -> None:
    seen_sequences: list[int | None] = []

    def monitor(request: Any) -> MonitorResult:
        return MonitorResult("bad", replacement={"tool": "safe"})

    def validator(event: CanonicalEvent, replacement: object) -> object:
        seen_sequences.append(event.sequence)
        return replacement

    runtime = Runtime(
        [
            _registration(
                monitor,
                allowed_reactions=frozenset({Reaction.REPLACE}),
                mandatory=False,
            )
        ],
        policy=DecisionPolicy(
            PolicyConfig(
                optional_reject_reaction=Reaction.REPLACE,
                allow_replacement_proposals=True,
            ),
            replacement_validator=validator,
        ),
    )
    event = decision_event(
        supported=frozenset(
            {
                Reaction.ALLOW,
                Reaction.LOG,
                Reaction.BLOCK,
                Reaction.REPLACE,
            }
        )
    )
    assert event.sequence is None

    try:
        decision = runtime.decide_sync(event)
    finally:
        runtime.close_sync()

    assert decision.reaction is Reaction.REPLACE
    assert decision.replacement == {"tool": "safe"}
    assert seen_sequences == [1]


def test_runtime_rejects_wrong_event_api_and_duplicate_identifiers() -> None:
    runtime = Runtime()
    decision = decision_event()
    observed = observation(1)
    duplicate = replace(observed, event_id="duplicate")
    try:
        with pytest.raises(ProtocolError, match="observation events only"):
            runtime.observe_sync(decision)
        with pytest.raises(ProtocolError, match="requires a decision event"):
            runtime.decide_sync(observed)
        runtime.observe_sync(duplicate)
        with pytest.raises(ProtocolError, match="duplicate event identifier"):
            runtime.observe_sync(duplicate)
    finally:
        runtime.close_sync()


def test_projection_and_abstraction_can_filter_delivery() -> None:
    calls: list[str] = []
    runtime = Runtime(
        [
            _registration(
                lambda request: calls.append("projection") or "ok",
                monitor_id="projection",
                projection=lambda event: None,
            ),
            _registration(
                lambda request: calls.append("abstraction") or "ok",
                monitor_id="abstraction",
                abstraction=lambda view: None,
            ),
        ]
    )
    try:
        runtime.observe_sync(observation(1))
        runtime.flush_sync()
    finally:
        runtime.close_sync()
    assert calls == []


@pytest.mark.parametrize(
    ("projection", "expected_trace_id"),
    [
        (None, "private-trace"),
        (
            FieldProjection(include=("kind", "scope.trace_id")),
            "private-trace",
        ),
        (
            FieldProjection(
                allow_all=True,
                exclude=("scope.trace_id",),
            ),
            None,
        ),
        (
            FieldProjection(
                allow_all=True,
                redact={"scope.trace_id": "hash"},
            ),
            "sha256:" + hashlib.sha256(canonical_json("private-trace").encode()).hexdigest(),
        ),
        (
            FieldProjection(
                allow_all=True,
                redact={"scope.trace_id": "drop"},
            ),
            None,
        ),
    ],
    ids=("default", "include", "exclude", "hash", "drop"),
)
def test_monitor_request_trace_id_respects_projection(
    projection: FieldProjection | None,
    expected_trace_id: str | None,
) -> None:
    requests: list[Any] = []
    changes: dict[str, object] = {}
    if projection is not None:
        changes["projection"] = projection
    runtime = Runtime(
        [
            _registration(
                lambda request: requests.append(request) or "ok",
                **changes,
            )
        ]
    )
    event = CanonicalEvent.create(
        source=observation(1).source,
        kind="test.observation",
        phase="after",
        scope=Scope(trace_id="private-trace"),
    )
    try:
        runtime.observe_sync(event)
        runtime.flush_sync()
    finally:
        runtime.close_sync()

    assert len(requests) == 1
    assert requests[0].trace_id == expected_trace_id
    assert requests[0].observation.get("scope", {}).get("trace_id") == expected_trace_id


@pytest.mark.asyncio
async def test_async_public_stats_reset_and_context_manager() -> None:
    class Monitor:
        resets = 0

        async def reset(self) -> None:
            self.resets += 1

        async def evaluate(self, request: Any) -> str:
            return "ok"

    monitor = Monitor()
    async with Runtime([_registration(monitor)]) as runtime:
        await runtime.observe(observation(1))
        await runtime.flush()
        await runtime.reset_monitors()
        stats = await runtime.stats()

    assert monitor.resets == 1
    assert stats["events"] == 1
    assert runtime.state is LifecycleState.STOPPED


def test_close_before_start_is_idempotent_and_runtime_cannot_restart() -> None:
    audit = MemoryAuditWriter()
    runtime = Runtime(audit_writer=audit)

    runtime.close_sync()
    runtime.close_sync()

    assert runtime.state is LifecycleState.STOPPED
    with pytest.raises(RuntimeClosedError, match="runtime is closed"):
        runtime.start_sync()


@pytest.mark.parametrize(
    "event_factory",
    [
        lambda: (observation(1),),
        lambda: (
            observation(1).with_sequence(2),
            observation(2).with_sequence(1),
        ),
        lambda: _duplicate_replay_events(),
    ],
)
def test_replay_rejects_invalid_sequences_and_identifiers(
    event_factory: Any,
) -> None:
    runtime = Runtime()
    try:
        with pytest.raises(ProtocolError):
            asyncio.run(runtime.replay(event_factory()))
    finally:
        runtime.close_sync()


def test_replay_is_single_use() -> None:
    runtime = Runtime()
    events = (observation(1).with_sequence(1),)
    try:
        asyncio.run(runtime.replay(events, reset=False))
        with pytest.raises(ProtocolError, match="fresh runtime"):
            asyncio.run(runtime.replay(events, reset=False))
    finally:
        runtime.close_sync()


def test_sync_monitor_returning_awaitable_is_supported() -> None:
    def monitor(request: Any) -> Any:
        async def result() -> str:
            return "ok"

        return result()

    runtime = Runtime([_registration(monitor)])
    try:
        decision = runtime.decide_sync(decision_event())
    finally:
        runtime.close_sync()
    assert decision.reaction is Reaction.ALLOW


def test_async_and_sync_advisory_handlers_and_failures_are_isolated() -> None:
    calls: list[tuple[str, int]] = []

    async def async_handler(event: CanonicalEvent, decision: Any) -> None:
        calls.append(("async", threading.get_ident()))

    async_runtime = Runtime(
        [_registration(lambda request: "bad")],
        advisory_handler=async_handler,
    )
    try:
        async_runtime.observe_sync(observation(1))
        async_runtime.flush_sync()
    finally:
        async_runtime.close_sync()

    def broken_handler(event: CanonicalEvent, decision: Any) -> None:
        raise RuntimeError("handler failed")

    broken_runtime = Runtime(
        [_registration(lambda request: "bad")],
        advisory_handler=broken_handler,
    )
    try:
        broken_runtime.observe_sync(observation(2))
        broken_runtime.flush_sync()
        assert broken_runtime.state is LifecycleState.DEGRADED
    finally:
        broken_runtime.close_sync()

    assert calls and calls[0][0] == "async"


@pytest.mark.asyncio
async def test_audit_failures_do_not_suppress_advisories_or_kill_monitor_worker(
    caplog: pytest.LogCaptureFixture,
) -> None:
    monitor_calls: list[int] = []
    handled: list[str] = []
    audit = SelectiveFailingAudit(
        {
            "write_response": -1,
            "write_decision": -1,
        }
    )

    def monitor(request: Any) -> str:
        monitor_calls.append(request.sequence)
        return "bad"

    runtime = Runtime(
        [_registration(monitor)],
        audit_writer=audit,
        advisory_handler=lambda event, decision: handled.append(event.event_id),
    )
    try:
        for index in (1, 2):
            await asyncio.wait_for(runtime.observe(observation(index)), timeout=1)
            await asyncio.wait_for(runtime.flush(), timeout=1)
        stats = await runtime.stats()
        state_before_close = runtime.state
    finally:
        await runtime.close()

    assert monitor_calls == [1, 2]
    assert len(handled) == 2
    assert audit.attempts["write_response"] == 2
    assert audit.attempts["write_decision"] == 2
    assert stats["monitor_responses"] == 2
    assert stats["decisions"] == 2
    assert stats["audit_errors"] == 4
    assert state_before_close is LifecycleState.DEGRADED
    assert runtime.state is LifecycleState.STOPPED
    assert "audit writer write_response failed" in caplog.text
    assert "audit writer write_decision failed" in caplog.text
    assert "monitor worker monitor failed" not in caplog.text


@pytest.mark.asyncio
async def test_all_audit_write_failures_preserve_held_decisions_and_worker_reuse() -> None:
    monitor_calls: list[int] = []
    audit = SelectiveFailingAudit(
        {
            "write_event": -1,
            "write_response": -1,
            "write_decision": -1,
        }
    )

    def monitor(request: Any) -> str:
        monitor_calls.append(request.sequence)
        return "ok"

    runtime = Runtime([_registration(monitor)], audit_writer=audit)
    try:
        decisions = [
            await asyncio.wait_for(runtime.decide(decision_event(deadline_ms=500)), timeout=1)
            for _ in range(2)
        ]
        stats = await runtime.stats()
        state_before_close = runtime.state
    finally:
        await runtime.close()

    assert monitor_calls == [1, 2]
    assert all(decision.reaction is Reaction.ALLOW for decision in decisions)
    assert all(decision.responses[0].status is ResponseStatus.RETURNED for decision in decisions)
    assert audit.attempts["write_event"] == 2
    assert audit.attempts["write_response"] == 2
    assert audit.attempts["write_decision"] == 2
    assert stats["events"] == 2
    assert stats["monitor_responses"] == 2
    assert stats["decisions"] == 2
    assert stats["audit_errors"] == 6
    assert state_before_close is LifecycleState.DEGRADED


@pytest.mark.asyncio
async def test_audit_failures_preserve_deadline_late_advisory_and_worker_reuse() -> None:
    monitor_calls: list[int] = []
    handled: list[str] = []
    audit = SelectiveFailingAudit(
        {
            "write_response": -1,
            "write_decision": -1,
        }
    )

    def slow_reject(request: Any) -> str:
        monitor_calls.append(request.sequence)
        time.sleep(0.03)
        return "bad"

    runtime = Runtime(
        [_registration(slow_reject)],
        audit_writer=audit,
        advisory_handler=lambda event, decision: handled.append(event.event_id),
    )
    observed = observation(2)
    try:
        event = decision_event(deadline_ms=2)
        decision = await asyncio.wait_for(runtime.decide(event), timeout=1)
        await asyncio.wait_for(runtime.flush(), timeout=1)
        await runtime.observe(observed)
        await asyncio.wait_for(runtime.flush(), timeout=1)
        stats = await runtime.stats()
    finally:
        await runtime.close()

    assert decision.responses[0].status is ResponseStatus.TIMEOUT
    assert monitor_calls == [1, 2]
    assert handled == [event.event_id, observed.event_id]
    assert audit.attempts["write_response"] == 3
    assert audit.attempts["write_decision"] == 3
    assert stats["monitor_responses"] == 3
    assert stats["monitor_late_responses"] == 1
    assert stats["decisions"] == 3
    assert stats["audit_errors"] == 6


@pytest.mark.asyncio
async def test_audit_flush_failure_is_reported_but_does_not_break_worker(
    caplog: pytest.LogCaptureFixture,
) -> None:
    monitor_calls: list[int] = []
    audit = SelectiveFailingAudit({"flush": 1})
    runtime = Runtime(
        [_registration(lambda request: monitor_calls.append(request.sequence) or "ok")],
        audit_writer=audit,
    )
    try:
        await runtime.observe(observation(1))
        with pytest.raises(OSError, match="flush failed"):
            await asyncio.wait_for(runtime.flush(), timeout=1)

        assert runtime.state is LifecycleState.DEGRADED
        assert (await runtime.stats())["audit_errors"] == 1

        await runtime.observe(observation(2))
        await asyncio.wait_for(runtime.flush(), timeout=1)
        stats = await runtime.stats()
    finally:
        await runtime.close()

    assert monitor_calls == [1, 2]
    assert stats["events"] == 2
    assert stats["monitor_responses"] == 2
    assert stats["audit_errors"] == 1
    assert "audit writer flush failed" in caplog.text


@pytest.mark.asyncio
async def test_audit_flush_failure_does_not_poison_replay_flags_or_strand_close() -> None:
    audit = SelectiveFailingAudit({"flush": -1})
    runtime = Runtime(
        [_registration(lambda request: "ok")],
        audit_writer=audit,
        shutdown_timeout_seconds=0.1,
    )
    with pytest.raises(OSError, match="flush failed"):
        await asyncio.wait_for(
            runtime.replay((observation(1).with_sequence(1),)),
            timeout=1,
        )
    stats = await runtime.stats()

    assert runtime._replaying is False
    assert runtime._offline_only is True
    assert runtime.state is LifecycleState.DEGRADED
    assert stats["replayed_events"] == 0
    assert stats["audit_errors"] == 1

    with pytest.raises(ExceptionGroup, match="errors while closing"):
        await asyncio.wait_for(runtime.close(), timeout=1)
    assert runtime.state is LifecycleState.STOPPED
    assert audit.attempts["flush"] == 2


def _duplicate_replay_events() -> tuple[CanonicalEvent, ...]:
    first = observation(1).with_sequence(1)
    second = replace(observation(2).with_sequence(2), event_id=first.event_id)
    return first, second
