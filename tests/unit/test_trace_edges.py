from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from agentic_rv.models import (
    TRACE_SCHEMA,
    CommonVerdict,
    Decision,
    MonitorResponse,
    Reaction,
    ResponseStatus,
)
from agentic_rv.trace import (
    JSONLTraceWriter,
    NullAuditWriter,
    iter_trace_records,
    read_events,
)
from tests.unit.test_runtime import observation


def _response(event_id: str = "event") -> MonitorResponse:
    return MonitorResponse(
        event_id=event_id,
        monitor_id="monitor",
        status=ResponseStatus.RETURNED,
        verdict=CommonVerdict.PERMIT,
    )


def test_null_audit_writer_accepts_all_record_types() -> None:
    writer = NullAuditWriter()
    event = observation(1).with_sequence(1)
    response = _response(event.event_id)
    decision = Decision(
        event_id=event.event_id,
        reaction=Reaction.ALLOW,
        responses=(response,),
        reason="permit",
    )

    assert writer.write_event(event) is None
    assert writer.write_response(response) is None
    assert writer.write_decision(decision) is None
    assert writer.flush() is None
    assert writer.close() is None


def test_trace_writer_transform_and_all_record_types(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "trace.jsonl"
    event = observation(1).with_sequence(1)
    transformed = replace(event, kind="transformed.event")
    response = _response(event.event_id)
    decision = Decision(
        event_id=event.event_id,
        reaction=Reaction.ALLOW,
        responses=(response,),
        reason="permit",
    )
    writer = JSONLTraceWriter(
        path,
        flush_each_record=False,
        event_transform=lambda original: transformed,
    )
    writer.write_event(event)
    writer.write_response(response)
    writer.write_decision(decision)
    writer.flush()
    writer.close()
    writer.close()

    records = list(iter_trace_records(path))
    assert [record["record_type"] for record in records] == [
        "event",
        "monitor_response",
        "decision",
    ]
    assert records[0]["data"]["kind"] == "transformed.event"  # type: ignore[index]
    assert [event.sequence for event in read_events(path)] == [1]


def test_trace_writer_rejects_writes_after_close(tmp_path: Path) -> None:
    writer = JSONLTraceWriter(tmp_path / "trace.jsonl")
    writer.close()
    writer.flush()

    with pytest.raises(RuntimeError, match="closed"):
        writer.write_event(observation(1).with_sequence(1))


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{\n", "invalid JSON"),
        ("[]\n", "trace record must be an object"),
        (
            json.dumps(
                {
                    "trace_schema": "future",
                    "record_type": "event",
                    "data": {},
                }
            ),
            "unsupported trace schema",
        ),
    ],
)
def test_trace_reader_rejects_corrupt_record_envelopes(
    tmp_path: Path,
    content: str,
    message: str,
) -> None:
    path = tmp_path / "trace.jsonl"
    path.write_text(f"\n{content}", encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        list(iter_trace_records(path))


def test_trace_reader_requires_object_event_data(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    path.write_text(
        json.dumps(
            {
                "trace_schema": TRACE_SCHEMA,
                "record_type": "event",
                "data": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="trace event data must be an object"):
        read_events(path)


def test_trace_reader_rejects_missing_sequences(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = JSONLTraceWriter(path)
    writer.write_event(observation(1))
    writer.close()

    with pytest.raises(ValueError, match="missing its canonical sequence"):
        read_events(path)


def test_trace_reader_rejects_duplicate_event_identifiers(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    first = observation(1).with_sequence(1)
    second = replace(
        observation(2).with_sequence(2),
        event_id=first.event_id,
    )
    writer = JSONLTraceWriter(path)
    writer.write_event(first)
    writer.write_event(second)
    writer.close()

    with pytest.raises(ValueError, match="duplicate event identifiers"):
        read_events(path)
