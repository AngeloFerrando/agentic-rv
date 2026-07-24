from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from agentic_rv import (
    MONITOR_RESULT_SCHEMA,
    CanonicalEvent,
    CommonVerdict,
    DecisionPoint,
    EventClassification,
    EventSource,
    MonitorRequest,
    MonitorResponse,
    Reaction,
    ResponseStatus,
)

SCHEMAS = Path(__file__).parents[2] / "schemas"


def _schema(name: str) -> dict[str, Any]:
    value = json.loads((SCHEMAS / name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    Draft202012Validator.check_schema(value)
    return value


def test_all_published_json_schemas_are_valid_draft_2020_12() -> None:
    for path in SCHEMAS.glob("*.schema.json"):
        _schema(path.name)


def test_public_models_validate_against_their_published_schemas() -> None:
    event = CanonicalEvent.create(
        source=EventSource("test", "test"),
        kind="test.call",
        phase="before",
        payload={"action": "read"},
        classification=EventClassification.DECISION,
        decision=DecisionPoint(
            frozenset({Reaction.ALLOW, Reaction.BLOCK}),
            100,
        ),
    ).with_sequence(1)
    request = MonitorRequest(
        monitor_id="monitor",
        event_id=event.event_id,
        sequence=1,
        observation={"kind": "test.call"},
        deadline_at=datetime.now(UTC),
    )
    response = MonitorResponse(
        event_id=event.event_id,
        monitor_id="monitor",
        status=ResponseStatus.RETURNED,
        verdict=CommonVerdict.PERMIT,
    )
    native_result = {
        "schema_version": MONITOR_RESULT_SCHEMA,
        "event_id": event.event_id,
        "monitor_id": "monitor",
        "verdict": "native-permit",
    }

    fixtures = (
        ("event-v1.schema.json", event.to_dict()),
        ("monitor-request-v1.schema.json", request.to_dict()),
        ("monitor-response-v1.schema.json", response.to_dict()),
        ("monitor-result-v1.schema.json", native_result),
    )
    for schema_name, value in fixtures:
        Draft202012Validator(_schema(schema_name)).validate(value)


def test_native_result_schema_distinguishes_verdict_and_no_verdict_shapes() -> None:
    validator = Draft202012Validator(_schema("monitor-result-v1.schema.json"))
    envelope = {
        "schema_version": MONITOR_RESULT_SCHEMA,
        "event_id": "event",
        "monitor_id": "monitor",
    }

    assert validator.is_valid(envelope)
    assert validator.is_valid({**envelope, "verdict": None, "diagnostics": {}})
    assert not validator.is_valid({**envelope, "diagnostics": {}})
    assert not validator.is_valid({**envelope, "verdict": "safe", "status": "returned"})
    assert not validator.is_valid({**envelope, "verdict": "safe", "final": "true"})
