"""Monitor-specific projection, redaction, and abstraction."""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Mapping, MutableMapping, MutableSequence, Sequence
from dataclasses import dataclass, field
from typing import Any

from agentic_rv.models import CanonicalEvent, JSONValue, canonical_json, thaw_json

REDACTION_STRATEGIES = frozenset({"drop", "mask", "hash"})
_MISSING = object()


@dataclass(frozen=True, slots=True)
class FieldProjection:
    """Select and redact canonical-event fields before user abstraction code runs.

    Paths use dot-separated mapping keys. ``*`` selects every key or list item at
    one level. An empty ``include`` is rejected unless ``allow_all`` is explicit.
    """

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    redact: Mapping[str, str] = field(default_factory=dict)
    allow_all: bool = False
    mask: str = "***"

    def __post_init__(self) -> None:
        if not self.allow_all and not self.include:
            raise ValueError("projection requires include paths or allow_all=True")
        invalid = {strategy for strategy in self.redact.values() if strategy not in REDACTION_STRATEGIES}
        if invalid:
            raise ValueError(f"unknown redaction strategies: {sorted(invalid)}")
        for path in (*self.include, *self.exclude, *self.redact):
            _parts(path)

    def __call__(self, event: CanonicalEvent) -> Mapping[str, JSONValue] | None:
        source = event.to_dict()
        if self.allow_all:
            selected: Any = copy.deepcopy(source)
        else:
            selected = {}
            for path in self.include:
                for concrete, value in _matches(source, _parts(path)):
                    _set(selected, concrete, copy.deepcopy(value))

        for path in self.exclude:
            for concrete, _ in tuple(_matches(selected, _parts(path))):
                _delete(selected, concrete)

        for path, strategy in self.redact.items():
            for concrete, value in tuple(_matches(selected, _parts(path))):
                if strategy == "drop":
                    _delete(selected, concrete)
                elif strategy == "mask":
                    _set(selected, concrete, self.mask)
                else:
                    digest = hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()
                    _set(selected, concrete, f"sha256:{digest}")
        return thaw_json(selected)  # type: ignore[return-value]


def identity_abstraction(view: Mapping[str, JSONValue]) -> JSONValue:
    """Preserve the authorised projected view as structured monitor input."""

    return thaw_json(view)


def _parts(path: str) -> tuple[str, ...]:
    if not isinstance(path, str) or not path.strip():
        raise ValueError("projection paths must be non-empty strings")
    parts = tuple(path.split("."))
    if any(not part for part in parts):
        raise ValueError(f"invalid projection path: {path!r}")
    return parts


def _matches(root: Any, parts: tuple[str, ...]) -> list[tuple[tuple[str | int, ...], Any]]:
    found: list[tuple[tuple[str | int, ...], Any]] = []

    def visit(value: Any, remaining: tuple[str, ...], concrete: tuple[str | int, ...]) -> None:
        if not remaining:
            found.append((concrete, value))
            return
        head, *tail = remaining
        rest = tuple(tail)
        if head == "*":
            if isinstance(value, Mapping):
                for key, item in value.items():
                    visit(item, rest, (*concrete, str(key)))
            elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
                for index, item in enumerate(value):
                    visit(item, rest, (*concrete, index))
            return
        if isinstance(value, Mapping) and head in value:
            visit(value[head], rest, (*concrete, head))
            return
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            try:
                index = int(head)
            except ValueError:
                return
            if -len(value) <= index < len(value):
                if index < 0:
                    index += len(value)
                visit(value[index], rest, (*concrete, index))

    visit(root, parts, ())
    return found


def _set(root: Any, path: tuple[str | int, ...], value: Any) -> None:
    if not path:
        raise ValueError("cannot replace the projection root")
    cursor = root
    for index, part in enumerate(path[:-1]):
        next_part = path[index + 1]
        if isinstance(part, int):
            if not isinstance(cursor, MutableSequence):
                raise TypeError("projection path crosses a non-list value")
            while len(cursor) <= part:
                cursor.append({} if isinstance(next_part, str) else [])
            if cursor[part] is None:
                cursor[part] = {} if isinstance(next_part, str) else []
            cursor = cursor[part]
        else:
            if not isinstance(cursor, MutableMapping):
                raise TypeError("projection path crosses a non-mapping value")
            if part not in cursor:
                cursor[part] = {} if isinstance(next_part, str) else []
            cursor = cursor[part]
    final = path[-1]
    if isinstance(final, int):
        if not isinstance(cursor, MutableSequence):
            raise TypeError("projection path terminates in a non-list value")
        while len(cursor) <= final:
            cursor.append(None)
        cursor[final] = value
    else:
        if not isinstance(cursor, MutableMapping):
            raise TypeError("projection path terminates in a non-mapping value")
        cursor[final] = value


def _delete(root: Any, path: tuple[str | int, ...]) -> None:
    if not path:
        return
    cursor = root
    for part in path[:-1]:
        if isinstance(part, int):
            if not isinstance(cursor, MutableSequence) or not (-len(cursor) <= part < len(cursor)):
                return
            cursor = cursor[part]
        else:
            if not isinstance(cursor, MutableMapping) or part not in cursor:
                return
            cursor = cursor[part]
    final = path[-1]
    if isinstance(final, int):
        if isinstance(cursor, MutableSequence) and -len(cursor) <= final < len(cursor):
            cursor[final] = None
    elif isinstance(cursor, MutableMapping):
        cursor.pop(final, None)
