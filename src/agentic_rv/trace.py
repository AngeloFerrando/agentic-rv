"""Versioned JSONL audit recording and canonical-event replay."""

from __future__ import annotations

import itertools
import json
import threading
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, Protocol, TextIO

from agentic_rv.models import (
    TRACE_SCHEMA,
    CanonicalEvent,
    Decision,
    MonitorResponse,
    thaw_json,
    utc_now,
)


class AuditWriter(Protocol):
    """Sink used by the runtime for events, monitor responses, and decisions."""

    def write_event(self, event: CanonicalEvent) -> None: ...

    def write_response(self, response: MonitorResponse) -> None: ...

    def write_decision(self, decision: Decision) -> None: ...

    def flush(self) -> None: ...

    def close(self) -> None: ...


class NullAuditWriter:
    """No-op audit sink."""

    def write_event(self, event: CanonicalEvent) -> None:
        return None

    def write_response(self, response: MonitorResponse) -> None:
        return None

    def write_decision(self, decision: Decision) -> None:
        return None

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


class JSONLTraceWriter:
    """Append-only, thread-safe JSONL audit writer."""

    def __init__(
        self,
        path: str | Path,
        *,
        flush_each_record: bool = True,
        event_transform: Callable[[CanonicalEvent], CanonicalEvent] | None = None,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file: TextIO = self.path.open("x", encoding="utf-8")
        self._flush_each_record = flush_each_record
        self._event_transform = event_transform
        self._lock = threading.Lock()
        self._closed = False

    def write_event(self, event: CanonicalEvent) -> None:
        if self._event_transform is not None:
            event = self._event_transform(event)
        self._write("event", event.to_dict())

    def write_response(self, response: MonitorResponse) -> None:
        self._write("monitor_response", response.to_dict())

    def write_decision(self, decision: Decision) -> None:
        self._write("decision", decision.to_dict())

    def _write(self, record_type: str, data: Mapping[str, Any]) -> None:
        record = {
            "trace_schema": TRACE_SCHEMA,
            "record_type": record_type,
            "recorded_at": utc_now().isoformat(),
            "data": thaw_json(data),
        }
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        with self._lock:
            if self._closed:
                raise RuntimeError("trace writer is closed")
            self._file.write(line)
            self._file.write("\n")
            if self._flush_each_record:
                self._file.flush()

    def flush(self) -> None:
        with self._lock:
            if not self._closed:
                self._file.flush()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._file.flush()
            self._file.close()
            self._closed = True


class MemoryAuditWriter:
    """In-memory audit sink useful in tests and embedded deployments."""

    def __init__(self) -> None:
        self.events: list[CanonicalEvent] = []
        self.responses: list[MonitorResponse] = []
        self.decisions: list[Decision] = []

    def write_event(self, event: CanonicalEvent) -> None:
        self.events.append(event)

    def write_response(self, response: MonitorResponse) -> None:
        self.responses.append(response)

    def write_decision(self, decision: Decision) -> None:
        self.decisions.append(decision)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


def iter_trace_records(path: str | Path) -> Iterator[Mapping[str, Any]]:
    """Yield validated raw trace records with line-numbered errors."""

    with Path(path).open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_number}: invalid JSON: {exc}") from exc
            if not isinstance(record, Mapping):
                raise ValueError(f"{path}:{line_number}: trace record must be an object")
            if record.get("trace_schema") != TRACE_SCHEMA:
                raise ValueError(f"{path}:{line_number}: unsupported trace schema")
            yield record


def read_events(path: str | Path) -> tuple[CanonicalEvent, ...]:
    """Read canonical events only, preserving their recorded delivery order."""

    events = [
        CanonicalEvent.from_dict(_mapping(record.get("data"), "trace event data"))
        for record in iter_trace_records(path)
        if record.get("record_type") == "event"
    ]
    sequences = [event.sequence for event in events]
    if any(sequence is None for sequence in sequences):
        raise ValueError("trace event is missing its canonical sequence")
    present = [int(sequence) for sequence in sequences if sequence is not None]
    if any(current <= previous for previous, current in itertools.pairwise(present)):
        raise ValueError("trace event sequences are not strictly increasing")
    identifiers = [event.event_id for event in events]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("trace contains duplicate event identifiers")
    return tuple(events)


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object")
    return value
