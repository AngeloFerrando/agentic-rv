from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from agentic_rv.errors import ProtocolError
from agentic_rv.monitors import MappingNormalizer, MonitorRegistration
from agentic_rv.runtime import Runtime
from agentic_rv.trace import JSONLTraceWriter, MemoryAuditWriter, read_events
from tests.conftest import decision_event
from tests.unit.test_runtime import RecordingMonitor, observation


def test_jsonl_trace_round_trip_and_replay_preserve_order(tmp_path: Path) -> None:
    trace_path = tmp_path / "trace.jsonl"
    monitor = RecordingMonitor()
    registration = MonitorRegistration(
        monitor_id="monitor",
        monitor=monitor,
        subscriptions=("test.*",),
        normalizer=MappingNormalizer.from_mapping({"ok": "permit", "bad": "reject"}),
    )
    runtime = Runtime([registration], audit_writer=JSONLTraceWriter(trace_path))
    runtime.observe_sync(observation(1))
    runtime.decide_sync(decision_event())
    runtime.flush_sync()
    runtime.close_sync()
    online_seen = tuple(monitor.seen)

    events = read_events(trace_path)
    replay_monitor = RecordingMonitor()
    replay_runtime = Runtime(
        [
            MonitorRegistration(
                monitor_id="monitor",
                monitor=replay_monitor,
                subscriptions=("test.*",),
                normalizer=MappingNormalizer.from_mapping({"ok": "permit", "bad": "reject"}),
            )
        ]
    )
    try:
        report = asyncio.run(replay_runtime.replay(events))
    finally:
        replay_runtime.close_sync()

    assert [event.sequence for event in events] == [1, 2]
    assert tuple(replay_monitor.seen) == online_seen
    assert len(report.responses) == 2


def test_trace_reader_rejects_duplicate_sequences(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    writer = JSONLTraceWriter(path)
    first = observation(1).with_sequence(1)
    second = observation(2).with_sequence(1)
    writer.write_event(first)
    writer.write_event(second)
    writer.close()

    with pytest.raises(ValueError, match="strictly increasing"):
        read_events(path)


def test_replay_is_exclusive_and_does_not_create_orphan_audit_rows() -> None:
    audit = MemoryAuditWriter()
    monitor = RecordingMonitor()
    runtime = Runtime(
        [
            MonitorRegistration(
                monitor_id="monitor",
                monitor=monitor,
                subscriptions=("test.*",),
                normalizer=MappingNormalizer.from_mapping({"ok": "permit", "bad": "reject"}),
            )
        ],
        audit_writer=audit,
    )
    events = (observation(1).with_sequence(10), observation(2).with_sequence(11))
    try:
        report = asyncio.run(runtime.replay(events))
        with pytest.raises(ProtocolError, match="offline replay"):
            runtime.observe_sync(observation(3))
    finally:
        runtime.close_sync()

    assert len(report.responses) == 2
    assert audit.events == []
    assert audit.responses == []
    assert audit.decisions == []


def test_trace_writer_is_exclusive_by_default(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    JSONLTraceWriter(path).close()
    with pytest.raises(FileExistsError):
        JSONLTraceWriter(path)
