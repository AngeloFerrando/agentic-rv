from __future__ import annotations

import sys
from dataclasses import dataclass, replace
from datetime import datetime
from types import ModuleType
from typing import Any

import pytest

from agentic_rv.models import (
    EVENT_SCHEMA,
    MONITOR_REQUEST_SCHEMA,
    MONITOR_RESPONSE_SCHEMA,
    MONITOR_RESULT_SCHEMA,
    CanonicalEvent,
    CommonVerdict,
    Correlation,
    Decision,
    DecisionPoint,
    EventSource,
    InterventionOutcome,
    MonitorRequest,
    MonitorResponse,
    MonitorResult,
    Reaction,
    ResponseStatus,
    Scope,
    canonical_json,
    thaw_json,
    to_jsonable,
)


def test_json_conversion_supports_common_sdk_object_shapes() -> None:
    @dataclass
    class Data:
        value: int

    class Model:
        def model_dump(self, **kwargs: Any) -> object:
            assert kwargs == {
                "mode": "json",
                "by_alias": True,
                "exclude_none": True,
            }
            return {"alias": 2}

    class LegacyModel:
        def model_dump(self) -> object:
            return {"legacy": 3}

    class DictObject:
        def to_dict(self) -> object:
            return {"dict": 4}

    assert to_jsonable(Data(1)) == {"value": 1}
    assert to_jsonable(Model()) == {"alias": 2}
    assert to_jsonable(LegacyModel()) == {"legacy": 3}
    assert to_jsonable(DictObject()) == {"dict": 4}
    assert to_jsonable({"values": {3, 1, 2}}) == {"values": [1, 2, 3]}
    assert to_jsonable(ValueError("safe message")) == {
        "type": "ValueError",
        "message": "safe message",
    }
    assert to_jsonable(datetime(2026, 1, 2, 3, 4, 5)) == ("2026-01-02T03:04:05+00:00")


def test_protobuf_like_values_use_message_to_dict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    google = ModuleType("google")
    protobuf = ModuleType("google.protobuf")
    json_format = ModuleType("google.protobuf.json_format")

    def message_to_dict(value: object, **kwargs: object) -> object:
        assert kwargs == {"preserving_proto_field_name": True}
        return {"protobuf": value.SerializeToString().decode()}  # type: ignore[attr-defined]

    json_format.MessageToDict = message_to_dict  # type: ignore[attr-defined]
    protobuf.json_format = json_format  # type: ignore[attr-defined]
    google.protobuf = protobuf  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.protobuf", protobuf)
    monkeypatch.setitem(sys.modules, "google.protobuf.json_format", json_format)

    class Message:
        DESCRIPTOR = object()

        def SerializeToString(self) -> bytes:
            return b"wire"

    assert to_jsonable(Message()) == {"protobuf": "wire"}


def test_broken_protobuf_conversion_falls_back_to_safe_unknown_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    json_format = ModuleType("google.protobuf.json_format")
    json_format.MessageToDict = lambda *args, **kwargs: (_ for _ in ()).throw(  # type: ignore[attr-defined]
        TypeError("bad protobuf")
    )
    monkeypatch.setitem(sys.modules, "google.protobuf.json_format", json_format)

    class Message:
        DESCRIPTOR = object()

        def SerializeToString(self) -> bytes:
            return b"wire"

    encoded = to_jsonable(Message())
    assert encoded["unserializable"] is True  # type: ignore[index]


@pytest.mark.parametrize(
    "factory",
    [
        lambda: EventSource(1, "id"),
        lambda: EventSource("type", " "),
        lambda: Scope(trace_id=""),
        lambda: Correlation(operation_id=""),
        lambda: Correlation(causal_event_ids=("",)),
        lambda: Correlation(protocol_ids=[]),
        lambda: DecisionPoint(frozenset({Reaction.ALLOW}), True),
        lambda: DecisionPoint(frozenset({Reaction.ALLOW}), 0),
        lambda: DecisionPoint(frozenset({"allow"}), 1),
        lambda: DecisionPoint(frozenset(), 1),
    ],
)
def test_context_and_decision_models_reject_invalid_programmatic_values(
    factory: Any,
) -> None:
    with pytest.raises((TypeError, ValueError)):
        factory()


def test_scope_and_correlation_normalize_and_round_trip() -> None:
    scope = Scope.from_dict(
        {
            "trace_id": 42,
            "path": [1, "node"],
            "node": "work",
        }
    )
    correlation = Correlation.from_dict(
        {
            "operation_id": 9,
            "causal_event_ids": [7],
            "protocol_ids": {"request": {"id": 1}},
        }
    )

    assert scope == Scope(trace_id="42", path=("1", "node"), node="work")
    assert correlation.operation_id == "9"
    assert correlation.causal_event_ids == ("7",)
    assert Correlation.from_dict(correlation.to_dict()) == correlation
    with pytest.raises(TypeError):
        correlation.protocol_ids["new"] = 2  # type: ignore[index]


@pytest.mark.parametrize(
    "changes",
    [
        {"schema_version": "unsupported"},
        {"classification": "observation"},
        {"posthoc_reactions": frozenset({"log"})},
        {"posthoc_reactions": frozenset()},
        {"event_id": 1},
        {"event_id": " "},
        {"observed_at": datetime(2026, 1, 1)},
        {"sequence": True},
        {"sequence": 0},
        {"payload": []},
    ],
)
def test_canonical_event_rejects_invalid_programmatic_values(
    changes: dict[str, object],
) -> None:
    event = CanonicalEvent.create(
        source=EventSource("test", "test"),
        kind="test.event",
        phase="after",
    )
    with pytest.raises((TypeError, ValueError)):
        replace(event, **changes)


def test_event_classification_and_wire_schema_consistency_are_enforced() -> None:
    decision = DecisionPoint(frozenset({Reaction.ALLOW}), 10)
    with pytest.raises(ValueError, match="observation events cannot"):
        CanonicalEvent.create(
            source=EventSource("test", "test"),
            kind="test.event",
            phase="after",
            decision=decision,
        )

    with pytest.raises(ValueError, match="unsupported event schema"):
        CanonicalEvent.from_dict({"schema_version": "future"})

    event = CanonicalEvent.create(
        source=EventSource("test", "test"),
        kind="test.event",
        phase="after",
    )
    wire = event.to_dict()
    wire["source"] = []
    with pytest.raises(TypeError, match="source must be a mapping"):
        CanonicalEvent.from_dict(wire)
    assert EVENT_SCHEMA in event.to_dict()["schema_version"]


@pytest.mark.parametrize(
    "changes",
    [
        {"schema_version": "unsupported"},
        {"monitor_id": ""},
        {"sequence": 0},
        {"sequence": True},
        {"deadline_at": datetime(2026, 1, 1)},
    ],
)
def test_monitor_request_rejects_invalid_values(
    changes: dict[str, object],
) -> None:
    request = MonitorRequest(
        monitor_id="monitor",
        event_id="event",
        sequence=1,
        observation={},
    )
    with pytest.raises(ValueError):
        replace(request, **changes)


def test_monitor_request_wire_boolean_and_schema_are_strict() -> None:
    request = MonitorRequest(
        monitor_id="monitor",
        event_id="event",
        sequence=1,
        observation={},
    )
    wire = request.to_dict()
    wire["decision"] = 1
    with pytest.raises(TypeError, match="decision must be boolean"):
        MonitorRequest.from_dict(wire)

    wire = request.to_dict()
    wire["schema_version"] = "future"
    with pytest.raises(ValueError, match="unsupported monitor request schema"):
        MonitorRequest.from_dict(wire)
    assert request.schema_version == MONITOR_REQUEST_SCHEMA


@pytest.mark.parametrize(
    "factory",
    [
        lambda: MonitorResult("permit", diagnostics=[]),
        lambda: MonitorResult("permit", final="yes"),
    ],
)
def test_monitor_result_rejects_invalid_values(factory: Any) -> None:
    with pytest.raises(TypeError):
        factory()


def test_monitor_result_freezes_all_open_values() -> None:
    result = MonitorResult(
        verdict={"native": [1]},
        diagnostics={"details": [2]},
        replacement={"new": [3]},
        final=False,
    )

    assert thaw_json(result.verdict) == {"native": [1]}
    assert thaw_json(result.diagnostics) == {"details": [2]}
    assert thaw_json(result.replacement) == {"new": [3]}
    with pytest.raises(TypeError):
        result.diagnostics["new"] = 4  # type: ignore[index]


def _response(**changes: object) -> MonitorResponse:
    values: dict[str, object] = {
        "event_id": "event",
        "monitor_id": "monitor",
        "status": ResponseStatus.RETURNED,
        "verdict": CommonVerdict.PERMIT,
    }
    values.update(changes)
    return MonitorResponse(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "changes",
    [
        {"event_id": ""},
        {"status": "returned"},
        {"diagnostics": []},
        {"allowed_reactions": frozenset({"allow"})},
        {"final": "yes"},
        {"latency_ms": -0.1},
    ],
)
def test_monitor_response_rejects_invalid_values(
    changes: dict[str, object],
) -> None:
    with pytest.raises((TypeError, ValueError)):
        _response(**changes)


def test_monitor_response_wire_schema_and_optional_boolean_are_strict() -> None:
    response = _response(
        native_verdict={"native": 1},
        diagnostics={"safe": True},
        replacement={"value": 2},
        final=False,
        allowed_reactions=frozenset({Reaction.ALLOW}),
    )
    assert MonitorResponse.from_dict(response.to_dict()) == response
    assert response.to_dict()["schema_version"] == MONITOR_RESPONSE_SCHEMA
    assert MONITOR_RESULT_SCHEMA != MONITOR_RESPONSE_SCHEMA

    wire = response.to_dict()
    wire["schema_version"] = "future"
    with pytest.raises(ValueError, match="unsupported monitor response schema"):
        MonitorResponse.from_dict(wire)

    wire = response.to_dict()
    wire["final"] = "false"
    with pytest.raises(TypeError, match="final must be boolean"):
        MonitorResponse.from_dict(wire)


@pytest.mark.parametrize(
    "factory",
    [
        lambda: Decision("", Reaction.ALLOW, (), "reason"),
        lambda: Decision("event", "allow", (), "reason"),
        lambda: Decision(
            "event",
            Reaction.ALLOW,
            (_response(), _response()),
            "reason",
        ),
        lambda: Decision(
            "event",
            Reaction.ALLOW,
            (_response(event_id="other"),),
            "reason",
        ),
        lambda: Decision(
            "event",
            Reaction.ALLOW,
            (),
            "reason",
            selected_at=datetime(2026, 1, 1),
        ),
        lambda: Decision("event", Reaction.REPLACE, (), "reason"),
    ],
)
def test_decision_rejects_invalid_values(factory: Any) -> None:
    with pytest.raises((TypeError, ValueError)):
        factory()


def test_decision_round_trip_and_wire_response_shape() -> None:
    decision = Decision(
        event_id="event",
        reaction=Reaction.REPLACE,
        responses=(_response(),),
        reason="replacement accepted",
        replacement={"value": 3},
        deadline_exceeded=True,
    )
    assert Decision.from_dict(decision.to_dict()) == decision
    assert canonical_json({"z": 1, "a": 2}) == '{"a":2,"z":1}'

    wire = decision.to_dict()
    wire["responses"] = "not-an-array"
    with pytest.raises(TypeError, match="responses must be an array"):
        Decision.from_dict(wire)


@pytest.mark.parametrize(
    "factory",
    [
        lambda: InterventionOutcome("", Reaction.LOG, True, "adapter"),
        lambda: InterventionOutcome("event", "log", True, "adapter"),
        lambda: InterventionOutcome("event", Reaction.LOG, True, "adapter", details=[]),
        lambda: InterventionOutcome(
            "event",
            Reaction.LOG,
            True,
            "adapter",
            applied_at=datetime(2026, 1, 1),
        ),
    ],
)
def test_intervention_outcome_rejects_invalid_values(factory: Any) -> None:
    with pytest.raises((TypeError, ValueError)):
        factory()


def test_intervention_outcome_round_trip_and_strict_success() -> None:
    outcome = InterventionOutcome(
        event_id="event",
        reaction=Reaction.BLOCK,
        success=False,
        adapter_id="adapter",
        details={"reason": "policy"},
        error="blocked",
    )
    assert InterventionOutcome.from_dict(outcome.to_dict()) == outcome

    wire = outcome.to_dict()
    wire["success"] = 0
    with pytest.raises(TypeError, match="success must be boolean"):
        InterventionOutcome.from_dict(wire)
