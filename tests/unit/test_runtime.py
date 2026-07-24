from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import pytest

from agentic_rv.models import (
    CanonicalEvent,
    CommonVerdict,
    EventSource,
    FailureMode,
    MonitorMode,
    MonitorResult,
    Reaction,
    ResponseStatus,
)
from agentic_rv.monitors import MappingNormalizer, MonitorRegistration
from agentic_rv.policy import DecisionPolicy, PolicyConfig
from agentic_rv.projection import FieldProjection
from agentic_rv.runtime import Runtime
from agentic_rv.trace import MemoryAuditWriter
from tests.conftest import decision_event

NORMALIZER = MappingNormalizer.from_mapping({"ok": "permit", "bad": "reject"})


@dataclass
class RecordingMonitor:
    seen: list[tuple[int, str]] = field(default_factory=list)

    def evaluate(self, request: Any) -> MonitorResult:
        self.seen.append((request.sequence, request.event_id))
        verdict = "bad" if request.observation.get("payload", {}).get("bad") else "ok"
        return MonitorResult(verdict)


def registration(monitor: Any, **overrides: Any) -> MonitorRegistration:
    values = {
        "monitor_id": "monitor",
        "monitor": monitor,
        "subscriptions": ("test.*",),
        "normalizer": NORMALIZER,
    }
    values.update(overrides)
    return MonitorRegistration(**values)


def observation(index: int) -> CanonicalEvent:
    return CanonicalEvent.create(
        source=EventSource("test", "test"),
        kind="test.observation",
        phase="after",
        payload={"index": index},
    )


def test_observations_and_decisions_reach_stateful_monitor_in_delivery_order() -> None:
    monitor = RecordingMonitor()
    with Runtime([registration(monitor)]) as runtime:
        first = runtime.observe_sync(observation(1))
        second_decision = runtime.decide_sync(decision_event())
        runtime.flush_sync()

    assert [sequence for sequence, _ in monitor.seen] == [1, 2]
    assert first.sequence == 1
    assert second_decision.reaction is Reaction.ALLOW


@pytest.mark.asyncio
async def test_observation_enqueue_does_not_wait_for_slow_monitor() -> None:
    class SlowMonitor:
        def evaluate(self, request: Any) -> str:
            time.sleep(0.15)
            return "ok"

    runtime = Runtime([registration(SlowMonitor())])
    started = time.perf_counter()
    await runtime.observe(observation(1))
    elapsed = time.perf_counter() - started
    await runtime.close()

    assert elapsed < 0.1


def test_blocking_decision_is_fail_safe_on_no_verdict() -> None:
    runtime = Runtime(
        [
            registration(
                lambda request: None,
                normalizer=NORMALIZER,
            )
        ]
    )
    try:
        decision = runtime.decide_sync(decision_event())
    finally:
        runtime.close_sync()

    assert decision.reaction is Reaction.BLOCK
    assert decision.responses[0].status is ResponseStatus.NO_VERDICT


def test_monitor_exception_obeys_fail_open() -> None:
    def broken(request: Any) -> str:
        raise RuntimeError("oracle unavailable")

    runtime = Runtime(
        [registration(broken)],
        policy=DecisionPolicy(PolicyConfig(failure_mode=FailureMode.OPEN)),
    )
    try:
        decision = runtime.decide_sync(decision_event())
    finally:
        runtime.close_sync()

    assert decision.reaction is Reaction.ALLOW
    assert decision.responses[0].status is ResponseStatus.ERROR


def test_timeout_finalizes_once_and_late_result_cannot_change_decision() -> None:
    audit = MemoryAuditWriter()

    def slow_reject(request: Any) -> str:
        time.sleep(0.08)
        return "bad"

    runtime = Runtime(
        [registration(slow_reject)],
        audit_writer=audit,
    )
    try:
        decision = runtime.decide_sync(decision_event(deadline_ms=15))
        assert decision.reaction is Reaction.BLOCK
        assert decision.responses[0].status is ResponseStatus.TIMEOUT
        runtime.flush_sync()
    finally:
        runtime.close_sync()

    assert len(audit.decisions) == 2
    assert audit.decisions[0] == decision
    assert audit.decisions[1].reaction is Reaction.LOG
    assert "post-hoc" in audit.decisions[1].reason
    assert any(response.late for response in audit.responses)


@pytest.mark.parametrize(
    ("failure_mode", "expected"),
    [
        (FailureMode.CLOSED, Reaction.BLOCK),
        (FailureMode.OPEN, Reaction.ALLOW),
        (FailureMode.OBSERVE_ONLY, Reaction.LOG),
    ],
)
def test_overall_deadline_expiry_uses_deployment_failure_policy(
    failure_mode: FailureMode,
    expected: Reaction,
) -> None:
    def just_too_slow(request: Any) -> str:
        time.sleep(0.02)
        return "ok"

    runtime = Runtime(
        [registration(just_too_slow)],
        policy=DecisionPolicy(PolicyConfig(failure_mode=failure_mode)),
    )
    try:
        decision = runtime.decide_sync(decision_event(deadline_ms=2))
        runtime.flush_sync()
    finally:
        runtime.close_sync()

    assert decision.deadline_exceeded
    assert decision.reaction is expected
    assert "deadline expired" in decision.reason


def test_timed_out_sync_monitor_never_processes_two_states_concurrently() -> None:
    lock = threading.Lock()
    active = 0
    maximum = 0

    def stateful(request: Any) -> str:
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return "ok"

    runtime = Runtime([registration(stateful)])
    try:
        runtime.decide_sync(decision_event(deadline_ms=10))
        runtime.decide_sync(decision_event(deadline_ms=10))
        runtime.flush_sync()
    finally:
        runtime.close_sync()

    assert maximum == 1


def test_asynchronous_monitor_never_holds_or_controls_decision() -> None:
    audit = MemoryAuditWriter()

    async def reject_later(request: Any) -> str:
        await asyncio.sleep(0.04)
        return "bad"

    runtime = Runtime(
        [
            registration(
                reject_later,
                mode=MonitorMode.ASYNCHRONOUS,
                deadline_ms=None,
            )
        ],
        audit_writer=audit,
    )
    try:
        started = time.perf_counter()
        decision = runtime.decide_sync(decision_event(deadline_ms=10))
        elapsed = time.perf_counter() - started
        runtime.flush_sync()
    finally:
        runtime.close_sync()

    assert decision.reaction is Reaction.ALLOW
    assert decision.responses == ()
    assert elapsed < 0.04
    assert any(response.verdict is CommonVerdict.REJECT for response in audit.responses)


def test_async_monitor_projection_failure_does_not_control_decision() -> None:
    def broken_projection(event: CanonicalEvent) -> Any:
        raise ValueError("bad projection")

    runtime = Runtime(
        [
            registration(
                lambda request: "bad",
                mode=MonitorMode.ASYNCHRONOUS,
                projection=broken_projection,
            )
        ]
    )
    try:
        decision = runtime.decide_sync(decision_event())
    finally:
        runtime.close_sync()

    assert decision.reaction is Reaction.ALLOW
    assert decision.responses == ()


def test_concurrent_publish_assigns_unique_total_sequence() -> None:
    monitor = RecordingMonitor()
    runtime = Runtime([registration(monitor)])
    try:
        with concurrent_pool(8) as pool:
            futures = [pool.submit(runtime.observe_sync, observation(index)) for index in range(100)]
            sequenced = [future.result() for future in futures]
        runtime.flush_sync()
    finally:
        runtime.close_sync()

    sequences = sorted(event.sequence for event in sequenced)
    assert sequences == list(range(1, 101))
    assert [sequence for sequence, _ in monitor.seen] == list(range(1, 101))


def test_projection_prevents_secret_reaching_monitor() -> None:
    seen: list[Any] = []

    def monitor(request: Any) -> str:
        seen.append(request.observation)
        return "ok"

    runtime = Runtime(
        [
            registration(
                monitor,
                projection=FieldProjection(include=("kind", "payload.public")),
            )
        ]
    )
    event = CanonicalEvent.create(
        source=EventSource("test", "test"),
        kind="test.observation",
        phase="after",
        payload={"public": "yes", "secret": "never"},
    )
    try:
        runtime.observe_sync(event)
        runtime.flush_sync()
    finally:
        runtime.close_sync()

    assert seen == [{"kind": "test.observation", "payload": {"public": "yes"}}]
    assert "never" not in repr(seen)


def test_delivery_gap_desynchronizes_monitor_and_forces_later_failure() -> None:
    entered = threading.Event()
    release = threading.Event()

    def blocking_monitor(request: Any) -> str:
        entered.set()
        release.wait(timeout=2)
        return "ok"

    runtime = Runtime(
        [registration(blocking_monitor, queue_size=1)],
    )
    try:
        runtime.observe_sync(observation(1))
        assert entered.wait(timeout=1)
        runtime.observe_sync(observation(2))
        runtime.observe_sync(observation(3))  # bounded queue drops and marks a gap
        release.set()
        runtime.flush_sync()
        decision = runtime.decide_sync(decision_event())
        stats = runtime.stats_sync()
    finally:
        release.set()
        runtime.close_sync()

    assert decision.reaction is Reaction.BLOCK
    assert decision.responses[0].status is ResponseStatus.ERROR
    assert "desynchronized" in decision.responses[0].diagnostics["error"]
    assert stats["monitor_dropped_deliveries"] == 1


@pytest.mark.asyncio
async def test_caller_cancellation_does_not_cancel_decision_finalization() -> None:
    audit = MemoryAuditWriter()

    async def delayed(request: Any) -> str:
        await asyncio.sleep(0.04)
        return "bad"

    runtime = Runtime([registration(delayed)], audit_writer=audit)
    task = asyncio.create_task(runtime.decide(decision_event(deadline_ms=200)))
    await asyncio.sleep(0.005)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.06)
    await runtime.flush()
    await runtime.close()

    assert len([item for item in audit.decisions if "post-hoc" not in item.reason]) == 1
    assert audit.decisions[0].reaction is Reaction.BLOCK


def test_posthoc_reject_is_selected_and_routed_to_handler() -> None:
    handled: list[tuple[CanonicalEvent, Any]] = []
    audit = MemoryAuditWriter()

    runtime = Runtime(
        [registration(lambda request: "bad")],
        audit_writer=audit,
        advisory_handler=lambda event, decision: handled.append((event, decision)),
    )
    event = CanonicalEvent.create(
        source=EventSource("test", "test"),
        kind="test.observation",
        phase="after",
        posthoc_reactions=frozenset({Reaction.LOG, Reaction.ESCALATE, Reaction.COMPENSATE}),
    )
    try:
        runtime.observe_sync(event)
        runtime.flush_sync()
    finally:
        runtime.close_sync()

    assert len(handled) == 1
    assert handled[0][0].event_id == event.event_id
    assert handled[0][1].reaction is Reaction.ESCALATE
    assert audit.decisions[-1] == handled[0][1]


def concurrent_pool(size: int) -> Any:
    from concurrent.futures import ThreadPoolExecutor

    return ThreadPoolExecutor(max_workers=size)
