from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime

import pytest

from agentic_rv.models import (
    CanonicalEvent,
    CommonVerdict,
    Correlation,
    DecisionPoint,
    EventClassification,
    EventSource,
    MonitorRequest,
    MonitorResponse,
    Reaction,
    ResponseStatus,
    Scope,
    to_jsonable,
)


def test_event_round_trip_preserves_open_payload_and_context() -> None:
    event = CanonicalEvent.create(
        source=EventSource("mcp", "primary"),
        kind="mcp.tool.call",
        phase="before",
        classification=EventClassification.DECISION,
        decision=DecisionPoint(frozenset({Reaction.ALLOW, Reaction.BLOCK}), 250),
        scope=Scope(
            trace_id="trace-1",
            run_id="run-1",
            path=("root", "researcher"),
            node="tools",
            branch="branch-a",
        ),
        correlation=Correlation(
            operation_id="operation-1",
            parent_event_id="parent",
            causal_event_ids=("cause",),
            protocol_ids={"mcp_request_id": 42},
        ),
        payload={"unknown_future_field": {"value": [1, 2, 3]}},
        metadata={"clock": "adapter-local"},
    ).with_sequence(9)

    restored = CanonicalEvent.from_dict(event.to_dict())

    assert restored.to_dict() == event.to_dict()
    assert restored.scope.path == ("root", "researcher")
    assert restored.correlation.protocol_ids["mcp_request_id"] == 42


def test_events_are_logically_immutable() -> None:
    event = CanonicalEvent.create(
        source=EventSource("test", "test"),
        kind="test.event",
        phase="after",
        payload={"nested": {"value": 1}},
    )

    with pytest.raises(TypeError):
        event.payload["new"] = 2  # type: ignore[index]
    with pytest.raises(TypeError):
        event.payload["nested"]["value"] = 2  # type: ignore[index]


def test_event_identifiers_are_unique() -> None:
    source = EventSource("test", "test")
    identifiers = {
        CanonicalEvent.create(source=source, kind="test.event", phase="after").event_id for _ in range(2_000)
    }
    assert len(identifiers) == 2_000


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (b"abc", {"encoding": "base64", "data": "YWJj"}),
        (uuid.UUID("12345678-1234-5678-1234-567812345678"), "12345678-1234-5678-1234-567812345678"),
        (datetime(2026, 1, 1, tzinfo=UTC), "2026-01-01T00:00:00+00:00"),
        (math.inf, "inf"),
    ],
)
def test_to_jsonable_handles_sdk_adjacent_values(value: object, expected: object) -> None:
    assert to_jsonable(value) == expected


def test_invalid_decision_shape_is_rejected() -> None:
    with pytest.raises(ValueError, match="require decision metadata"):
        CanonicalEvent.create(
            source=EventSource("test", "test"),
            kind="test.event",
            phase="before",
            classification=EventClassification.DECISION,
        )


def test_sequence_cannot_be_reassigned() -> None:
    event = CanonicalEvent.create(
        source=EventSource("test", "test"),
        kind="test.event",
        phase="after",
    ).with_sequence(1)
    with pytest.raises(ValueError, match="already has sequence"):
        event.with_sequence(2)


def test_monitor_wire_models_round_trip_and_freeze_input() -> None:
    request = MonitorRequest(
        monitor_id="m",
        event_id="e",
        sequence=1,
        observation={"items": [1, 2]},
    )
    restored_request = MonitorRequest.from_dict(request.to_dict())
    response = MonitorResponse(
        event_id="e",
        monitor_id="m",
        status=ResponseStatus.RETURNED,
        verdict=CommonVerdict.PERMIT,
        native_verdict="pass",
        diagnostics={"prefix": "safe"},
        allowed_reactions=frozenset({Reaction.ALLOW, Reaction.LOG}),
    )
    restored_response = MonitorResponse.from_dict(response.to_dict())

    assert restored_request.to_dict() == request.to_dict()
    assert restored_response.to_dict() == response.to_dict()
    with pytest.raises(TypeError):
        request.observation["items"] = []  # type: ignore[index]


def test_unknown_objects_are_serialized_without_repr_or_memory_address() -> None:
    class SecretObject:
        def __repr__(self) -> str:
            return "<password=hunter2 at 0x123456>"

    encoded = to_jsonable(SecretObject())

    assert encoded == {
        "type": f"{SecretObject.__module__}.{SecretObject.__qualname__}",
        "unserializable": True,
    }
    assert "hunter2" not in str(encoded)


def test_cyclic_and_non_string_keyed_payloads_are_rejected() -> None:
    cyclic: list[object] = []
    cyclic.append(cyclic)

    with pytest.raises(TypeError, match="cyclic"):
        to_jsonable(cyclic)
    with pytest.raises(TypeError, match="keys must be strings"):
        to_jsonable({1: "value"})


def test_decision_point_requires_a_noop_baseline() -> None:
    with pytest.raises(ValueError, match="allow or log"):
        DecisionPoint(frozenset({Reaction.BLOCK}), 100)


def test_public_models_reject_raw_enum_strings() -> None:
    with pytest.raises(TypeError, match="classification"):
        CanonicalEvent(
            source=EventSource("test", "test"),
            kind="test.event",
            phase="after",
            classification="observation",  # type: ignore[arg-type]
        )
