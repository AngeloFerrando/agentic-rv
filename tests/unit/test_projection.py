from __future__ import annotations

from typing import Any

import pytest

from agentic_rv.projection import FieldProjection


def test_projection_only_exposes_authorized_fields(observation_event: Any) -> None:
    projection = FieldProjection(
        include=("event_id", "kind", "payload.public", "payload.nested.value"),
    )

    view = projection(observation_event)

    assert view is not None
    assert view["kind"] == "test.observation"
    assert view["payload"] == {"public": "visible", "nested": {"value": 7}}
    assert "secret" not in view["payload"]
    assert "metadata" not in view


def test_redaction_runs_before_user_abstraction(observation_event: Any) -> None:
    seen: list[dict[str, Any]] = []
    projection = FieldProjection(
        include=("payload",),
        redact={"payload.secret": "drop", "payload.nested.value": "mask"},
    )

    view = projection(observation_event)
    seen.append(dict(view or {}))

    assert seen == [{"payload": {"public": "visible", "nested": {"value": "***"}}}]


def test_hash_redaction_is_deterministic_and_does_not_leak_value(observation_event: Any) -> None:
    projection = FieldProjection(
        include=("payload.secret",),
        redact={"payload.secret": "hash"},
    )

    first = projection(observation_event)
    second = projection(observation_event)

    assert first == second
    hashed = first["payload"]["secret"]  # type: ignore[index]
    assert hashed.startswith("sha256:")
    assert "hidden" not in hashed


def test_wildcard_projection_selects_each_list_item(observation_event: Any) -> None:
    event = observation_event.__class__.create(
        source=observation_event.source,
        kind=observation_event.kind,
        phase=observation_event.phase,
        payload={"items": [{"name": "a", "secret": 1}, {"name": "b", "secret": 2}]},
    )
    projection = FieldProjection(include=("payload.items.*.name",))

    assert projection(event) == {"payload": {"items": [{"name": "a"}, {"name": "b"}]}}


def test_projection_requires_explicit_all_access() -> None:
    with pytest.raises(ValueError, match="include paths"):
        FieldProjection()


def test_unknown_redaction_strategy_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown redaction"):
        FieldProjection(include=("payload",), redact={"payload.secret": "encrypt"})
