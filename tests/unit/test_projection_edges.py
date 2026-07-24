from __future__ import annotations

from typing import Any

import pytest

import agentic_rv.projection as projection_module
from agentic_rv.models import CanonicalEvent, EventSource
from agentic_rv.projection import FieldProjection, identity_abstraction


def _event(payload: object) -> CanonicalEvent:
    return CanonicalEvent.create(
        source=EventSource("test", "test"),
        kind="test.event",
        phase="after",
        payload=payload,  # type: ignore[arg-type]
    )


def test_allow_all_can_exclude_and_redact_wildcard_mapping_fields() -> None:
    event = _event(
        {
            "users": {
                "alice": {"token": "a", "role": "admin"},
                "bob": {"token": "b", "role": "reader"},
            },
            "remove": True,
        }
    )
    projection = FieldProjection(
        allow_all=True,
        exclude=("payload.remove",),
        redact={"payload.users.*.token": "mask"},
        mask="[redacted]",
    )

    view = projection(event)

    assert view["payload"] == {  # type: ignore[index]
        "users": {
            "alice": {"token": "[redacted]", "role": "admin"},
            "bob": {"token": "[redacted]", "role": "reader"},
        }
    }
    assert event.payload["remove"] is True


def test_numeric_and_negative_list_projection_paths() -> None:
    event = _event(
        {
            "items": [
                {"name": "first", "secret": "a"},
                {"name": "last", "secret": "b"},
            ]
        }
    )

    first = FieldProjection(include=("payload.items.0.name",))(event)
    last = FieldProjection(include=("payload.items.-1.name",))(event)
    missing = FieldProjection(
        include=("payload.items.not-an-index", "payload.items.99"),
    )(event)

    assert first == {"payload": {"items": [{"name": "first"}]}}
    assert last == {"payload": {"items": [{}, {"name": "last"}]}}
    assert missing == {}


def test_negative_list_indexes_work_for_exclusion_and_redaction() -> None:
    event = _event(
        {
            "items": [
                {"name": "first", "secret": "a"},
                {"name": "last", "secret": "b"},
            ]
        }
    )
    projection = FieldProjection(
        allow_all=True,
        exclude=("payload.items.-1.name",),
        redact={"payload.items.-1.secret": "mask"},
    )

    view = projection(event)

    assert view["payload"]["items"] == [  # type: ignore[index]
        {"name": "first", "secret": "a"},
        {"secret": "***"},
    ]


def test_wildcard_list_drop_preserves_positions_as_null() -> None:
    event = _event({"items": [{"secret": 1}, {"secret": 2}]})
    projection = FieldProjection(
        include=("payload.items",),
        redact={"payload.items.*.secret": "drop"},
    )

    assert projection(event) == {"payload": {"items": [{}, {}]}}


def test_identity_abstraction_returns_mutable_plain_copy() -> None:
    source = {"nested": {"items": (1, 2)}}
    abstracted = identity_abstraction(source)

    assert abstracted == {"nested": {"items": [1, 2]}}
    assert abstracted is not source


@pytest.mark.parametrize("path", ["", " ", "payload..secret"])
def test_projection_path_validation(path: str) -> None:
    with pytest.raises(ValueError):
        FieldProjection(include=(path,))


def test_projection_mutation_helpers_build_and_delete_nested_containers() -> None:
    value: dict[str, Any] = {}
    projection_module._set(value, ("items", 1, "name"), "second")
    projection_module._set(value, ("items", 0, "name"), "first")
    assert value == {
        "items": [
            {"name": "first"},
            {"name": "second"},
        ]
    }

    projection_module._delete(value, ("items", 0))
    projection_module._delete(value, ("items", 1, "name"))
    assert value == {"items": [None, {}]}


def test_projection_mutation_helpers_reject_invalid_container_crossings() -> None:
    with pytest.raises(ValueError, match="projection root"):
        projection_module._set({}, (), "value")
    with pytest.raises(TypeError, match="crosses a non-list"):
        projection_module._set({}, (0, "key"), "value")
    with pytest.raises(TypeError, match="crosses a non-mapping"):
        projection_module._set({"key": []}, ("key", "nested", "value"), 1)
    with pytest.raises(TypeError, match="terminates in a non-list"):
        projection_module._set({}, (0,), "value")
    with pytest.raises(TypeError, match="terminates in a non-mapping"):
        projection_module._set([], ("key",), "value")


def test_projection_delete_is_noop_for_missing_or_mismatched_paths() -> None:
    value: dict[str, Any] = {"items": [{"name": "first"}], "scalar": 1}
    projection_module._delete(value, ())
    projection_module._delete(value, ("missing", "key"))
    projection_module._delete(value, ("items", 9, "name"))
    projection_module._delete(value, ("scalar", "nested"))
    projection_module._delete(value, ("items", "not-a-list-index"))

    assert value == {"items": [{"name": "first"}], "scalar": 1}
