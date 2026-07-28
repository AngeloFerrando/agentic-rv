"""Versioned data models shared by adapters, monitors, policy, and replay."""

from __future__ import annotations

import base64
import dataclasses
import json
import math
import types
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, TypeAlias, cast

EVENT_SCHEMA = "agentic-rv.event/v1"
MONITOR_REQUEST_SCHEMA = "agentic-rv.monitor-request/v1"
MONITOR_RESULT_SCHEMA = "agentic-rv.monitor-result/v1"
MONITOR_RESPONSE_SCHEMA = "agentic-rv.monitor-response/v1"
TRACE_SCHEMA = "agentic-rv.trace/v1"

JSONScalar: TypeAlias = bool | int | float | str | None
JSONValue: TypeAlias = JSONScalar | Mapping[str, "JSONValue"] | Sequence["JSONValue"]


class EventClassification(StrEnum):
    """Whether delivery may suspend a still-controllable operation."""

    OBSERVATION = "observation"
    DECISION = "decision"


class MonitorMode(StrEnum):
    """Whether a monitor participates in an online decision deadline."""

    SYNCHRONOUS = "synchronous"
    ASYNCHRONOUS = "asynchronous"


class CommonVerdict(StrEnum):
    """Backend-independent verdict domain used by decision policies."""

    PERMIT = "permit"
    REJECT = "reject"
    INCONCLUSIVE = "inconclusive"
    ERROR = "error"


class ResponseStatus(StrEnum):
    """How a monitor invocation completed."""

    RETURNED = "returned"
    NO_VERDICT = "no_verdict"
    TIMEOUT = "timeout"
    ERROR = "error"


class Reaction(StrEnum):
    """Backend-neutral reactions from the paper."""

    ALLOW = "allow"
    LOG = "log"
    BLOCK = "block"
    PAUSE = "pause"
    REQUEST_APPROVAL = "request_approval"
    REPLACE = "replace"
    ESCALATE = "escalate"
    ABORT = "abort"
    COMPENSATE = "compensate"


class FailureMode(StrEnum):
    """Policy for mandatory monitor errors, timeouts, or inconclusive results."""

    OPEN = "open"
    CLOSED = "closed"
    OBSERVE_ONLY = "observe_only"


class LifecycleState(StrEnum):
    """Runtime lifecycle state."""

    CREATED = "created"
    STARTING = "starting"
    RUNNING = "running"
    DEGRADED = "degraded"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp."""

    return datetime.now(UTC)


def _protobuf_to_dict(value: Any) -> Mapping[str, Any] | None:
    if not hasattr(value, "DESCRIPTOR") or not hasattr(value, "SerializeToString"):
        return None
    try:
        from google.protobuf.json_format import MessageToDict  # type: ignore[import-untyped]

        return cast(
            Mapping[str, Any],
            MessageToDict(value, preserving_proto_field_name=True),
        )
    except (ImportError, TypeError, ValueError):
        return None


def to_jsonable(value: Any) -> JSONValue:
    """Convert SDK values into a deterministic JSON-compatible representation."""

    return _to_jsonable(value, set())


def _to_jsonable(value: Any, active: set[int]) -> JSONValue:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        return value
    if isinstance(value, StrEnum):
        return str(value)
    if isinstance(value, datetime):
        timestamp = value
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        return str(timestamp.astimezone(UTC).isoformat())
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, bytes):
        return {"encoding": "base64", "data": base64.b64encode(value).decode("ascii")}
    is_container = (
        dataclasses.is_dataclass(value)
        or isinstance(value, (Mapping, Sequence, set, frozenset))
        or callable(getattr(value, "model_dump", None))
        or callable(getattr(value, "to_dict", None))
    )
    identity = id(value)
    if is_container:
        if identity in active:
            raise TypeError(f"cyclic value cannot be serialized: {type(value).__qualname__}")
        active.add(identity)
    try:
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            return {
                field_.name: _to_jsonable(getattr(value, field_.name), active)
                for field_ in dataclasses.fields(value)
            }
        protobuf = _protobuf_to_dict(value)
        if protobuf is not None:
            return _to_jsonable(protobuf, active)
        model_dump = getattr(value, "model_dump", None)
        if callable(model_dump):
            try:
                return _to_jsonable(
                    model_dump(mode="json", by_alias=True, exclude_none=True),
                    active,
                )
            except TypeError:
                return _to_jsonable(model_dump(), active)
        as_dict = getattr(value, "to_dict", None)
        if callable(as_dict):
            return _to_jsonable(as_dict(), active)
        if isinstance(value, Mapping):
            result: dict[str, JSONValue] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise TypeError(f"JSON object keys must be strings, got {type(key).__qualname__}")
                if key in result:
                    raise TypeError(f"duplicate JSON object key: {key!r}")
                result[key] = _to_jsonable(item, active)
            return result
        if isinstance(value, (set, frozenset)):
            converted = [_to_jsonable(item, active) for item in value]
            return sorted(
                converted,
                key=lambda item: json.dumps(
                    item,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ),
            )
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            return [_to_jsonable(item, active) for item in value]
    finally:
        if is_container:
            active.discard(identity)
    if isinstance(value, BaseException):
        return {"type": type(value).__name__, "message": str(value)}
    return {
        "type": f"{type(value).__module__}.{type(value).__qualname__}",
        "unserializable": True,
    }


def freeze_json(value: Any) -> JSONValue:
    """Copy a JSON-like value into recursively immutable containers."""

    converted = to_jsonable(value)
    if isinstance(converted, Mapping):
        return types.MappingProxyType({key: freeze_json(item) for key, item in converted.items()})
    if isinstance(converted, Sequence) and not isinstance(converted, (str, bytes, bytearray)):
        return tuple(freeze_json(item) for item in converted)
    return converted


def thaw_json(value: Any) -> JSONValue:
    """Return ordinary dict/list containers suitable for JSON encoders."""

    if isinstance(value, Mapping):
        return {str(key): thaw_json(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [thaw_json(item) for item in value]
    return to_jsonable(value)


@dataclass(frozen=True, slots=True)
class EventSource:
    """Adapter type and deployment-local adapter instance."""

    adapter_type: str
    adapter_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.adapter_type, str) or not isinstance(self.adapter_id, str):
            raise TypeError("event source fields must be strings")
        if not self.adapter_type.strip() or not self.adapter_id.strip():
            raise ValueError("event source fields must not be empty")

    def to_dict(self) -> dict[str, str]:
        return {"adapter_type": self.adapter_type, "adapter_id": self.adapter_id}


@dataclass(frozen=True, slots=True)
class Scope:
    """Execution scope, including nested graphs and concurrent branches."""

    trace_id: str | None = None
    run_id: str | None = None
    path: tuple[str, ...] = ()
    node: str | None = None
    branch: str | None = None

    def __post_init__(self) -> None:
        for label, value in (
            ("trace_id", self.trace_id),
            ("run_id", self.run_id),
            ("node", self.node),
            ("branch", self.branch),
        ):
            if value is not None and (not isinstance(value, str) or not value):
                raise ValueError(f"scope {label} must be a non-empty string or null")
        object.__setattr__(self, "path", tuple(str(item) for item in self.path))

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "trace_id": self.trace_id,
            "run_id": self.run_id,
            "path": list(self.path),
            "node": self.node,
            "branch": self.branch,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Scope:
        return cls(
            trace_id=_optional_str(data.get("trace_id")),
            run_id=_optional_str(data.get("run_id")),
            path=tuple(str(item) for item in data.get("path", ())),
            node=_optional_str(data.get("node")),
            branch=_optional_str(data.get("branch")),
        )


@dataclass(frozen=True, slots=True)
class Correlation:
    """Causal and protocol identifiers retained across adapter boundaries."""

    operation_id: str | None = None
    parent_event_id: str | None = None
    causal_event_ids: tuple[str, ...] = ()
    protocol_ids: Mapping[str, JSONValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for label, value in (
            ("operation_id", self.operation_id),
            ("parent_event_id", self.parent_event_id),
        ):
            if value is not None and (not isinstance(value, str) or not value):
                raise ValueError(f"correlation {label} must be a non-empty string or null")
        object.__setattr__(
            self,
            "causal_event_ids",
            tuple(str(item) for item in self.causal_event_ids),
        )
        if any(not item for item in self.causal_event_ids):
            raise ValueError("causal event identifiers must not be empty")
        if not isinstance(self.protocol_ids, Mapping):
            raise TypeError("correlation protocol_ids must be a mapping")
        object.__setattr__(self, "protocol_ids", freeze_json(self.protocol_ids))

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "operation_id": self.operation_id,
            "parent_event_id": self.parent_event_id,
            "causal_event_ids": list(self.causal_event_ids),
            "protocol_ids": thaw_json(self.protocol_ids),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Correlation:
        return cls(
            operation_id=_optional_str(data.get("operation_id")),
            parent_event_id=_optional_str(data.get("parent_event_id")),
            causal_event_ids=tuple(str(item) for item in data.get("causal_event_ids", ())),
            protocol_ids=_mapping(data.get("protocol_ids", {}), "correlation.protocol_ids"),
        )


@dataclass(frozen=True, slots=True)
class DecisionPoint:
    """Control capabilities that are live while a decision event is held."""

    supported_reactions: frozenset[Reaction]
    deadline_ms: int

    def __post_init__(self) -> None:
        if not isinstance(self.deadline_ms, int) or isinstance(self.deadline_ms, bool):
            raise TypeError("decision deadline_ms must be an integer")
        if self.deadline_ms <= 0:
            raise ValueError("decision deadline_ms must be positive")
        if not all(isinstance(item, Reaction) for item in self.supported_reactions):
            raise TypeError("supported_reactions must contain Reaction values")
        if not self.supported_reactions:
            raise ValueError("a decision event must advertise at least one reaction")
        if not {Reaction.ALLOW, Reaction.LOG}.intersection(self.supported_reactions):
            raise ValueError("a decision point must support allow or log as a no-op baseline")

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "supported_reactions": sorted(item.value for item in self.supported_reactions),
            "deadline_ms": self.deadline_ms,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DecisionPoint:
        return cls(
            supported_reactions=frozenset(Reaction(str(item)) for item in data["supported_reactions"]),
            deadline_ms=int(data["deadline_ms"]),
        )


@dataclass(frozen=True, slots=True)
class CanonicalEvent:
    """The open, versioned event envelope delivered in a total runtime order."""

    source: EventSource
    kind: str
    phase: str
    classification: EventClassification = EventClassification.OBSERVATION
    scope: Scope = field(default_factory=Scope)
    correlation: Correlation = field(default_factory=Correlation)
    payload: Mapping[str, JSONValue] = field(default_factory=dict)
    metadata: Mapping[str, JSONValue] = field(default_factory=dict)
    posthoc_reactions: frozenset[Reaction] = field(default_factory=lambda: frozenset({Reaction.LOG}))
    decision: DecisionPoint | None = None
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    observed_at: datetime = field(default_factory=utc_now)
    sequence: int | None = None
    schema_version: str = EVENT_SCHEMA

    def __post_init__(self) -> None:
        if self.schema_version != EVENT_SCHEMA:
            raise ValueError(f"unsupported event schema: {self.schema_version!r}")
        if not isinstance(self.classification, EventClassification):
            raise TypeError("classification must be EventClassification")
        if not all(isinstance(item, Reaction) for item in self.posthoc_reactions):
            raise TypeError("posthoc_reactions must contain Reaction values")
        if not self.posthoc_reactions:
            raise ValueError("posthoc_reactions must not be empty")
        if not all(isinstance(value, str) for value in (self.event_id, self.kind, self.phase)):
            raise TypeError("event_id, kind, and phase must be strings")
        if not self.event_id.strip() or not self.kind.strip() or not self.phase.strip():
            raise ValueError("event_id, kind, and phase must not be empty")
        if self.observed_at.tzinfo is None:
            raise ValueError("observed_at must be timezone-aware")
        if self.sequence is not None and (
            not isinstance(self.sequence, int) or isinstance(self.sequence, bool)
        ):
            raise TypeError("sequence must be an integer or null")
        if self.sequence is not None and self.sequence < 1:
            raise ValueError("sequence must be positive")
        if not isinstance(self.payload, Mapping) or not isinstance(self.metadata, Mapping):
            raise TypeError("event payload and metadata must be mappings")
        if self.classification is EventClassification.DECISION and self.decision is None:
            raise ValueError("decision events require decision metadata")
        if self.classification is EventClassification.OBSERVATION and self.decision is not None:
            raise ValueError("observation events cannot carry decision metadata")
        object.__setattr__(self, "payload", freeze_json(self.payload))
        object.__setattr__(self, "metadata", freeze_json(self.metadata))

    @classmethod
    def create(
        cls,
        *,
        source: EventSource,
        kind: str,
        phase: str,
        payload: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
        scope: Scope | None = None,
        correlation: Correlation | None = None,
        posthoc_reactions: frozenset[Reaction] | None = None,
        classification: EventClassification = EventClassification.OBSERVATION,
        decision: DecisionPoint | None = None,
    ) -> CanonicalEvent:
        return cls(
            source=source,
            kind=kind,
            phase=phase,
            payload=payload or {},
            metadata=metadata or {},
            scope=scope or Scope(),
            correlation=correlation or Correlation(),
            posthoc_reactions=posthoc_reactions
            if posthoc_reactions is not None
            else frozenset({Reaction.LOG}),
            classification=classification,
            decision=decision,
        )

    def with_sequence(self, sequence: int) -> CanonicalEvent:
        if self.sequence is not None and self.sequence != sequence:
            raise ValueError(f"event {self.event_id} already has sequence {self.sequence}")
        return replace(self, sequence=sequence)

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "sequence": self.sequence,
            "observed_at": self.observed_at.astimezone(UTC).isoformat(),
            "source": self.source.to_dict(),
            "kind": self.kind,
            "phase": self.phase,
            "classification": self.classification.value,
            "scope": self.scope.to_dict(),
            "correlation": self.correlation.to_dict(),
            "payload": thaw_json(self.payload),
            "metadata": thaw_json(self.metadata),
            "posthoc_reactions": sorted(item.value for item in self.posthoc_reactions),
            "decision": self.decision.to_dict() if self.decision else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CanonicalEvent:
        schema = str(data.get("schema_version", ""))
        if schema != EVENT_SCHEMA:
            raise ValueError(f"unsupported event schema: {schema!r}")
        observed_at = datetime.fromisoformat(str(data["observed_at"]).replace("Z", "+00:00"))
        decision_data = data.get("decision")
        return cls(
            schema_version=schema,
            event_id=str(data["event_id"]),
            sequence=int(data["sequence"]) if data.get("sequence") is not None else None,
            observed_at=observed_at,
            source=EventSource(**_mapping(data["source"], "source")),
            kind=str(data["kind"]),
            phase=str(data["phase"]),
            classification=EventClassification(str(data["classification"])),
            scope=Scope.from_dict(_mapping(data.get("scope", {}), "scope")),
            correlation=Correlation.from_dict(_mapping(data.get("correlation", {}), "correlation")),
            payload=_mapping(data.get("payload", {}), "payload"),
            metadata=_mapping(data.get("metadata", {}), "metadata"),
            posthoc_reactions=frozenset(
                Reaction(str(item)) for item in data.get("posthoc_reactions", [Reaction.LOG.value])
            ),
            decision=(
                DecisionPoint.from_dict(_mapping(decision_data, "decision"))
                if decision_data is not None
                else None
            ),
        )


@dataclass(frozen=True, slots=True)
class MonitorRequest:
    """Envelope passed to every monitor, independent of its formalism."""

    monitor_id: str
    event_id: str
    sequence: int
    observation: JSONValue
    trace_id: str | None = None
    decision: bool = False
    offline: bool = False
    deadline_at: datetime | None = None
    schema_version: str = MONITOR_REQUEST_SCHEMA

    def __post_init__(self) -> None:
        if self.schema_version != MONITOR_REQUEST_SCHEMA:
            raise ValueError(f"unsupported monitor request schema: {self.schema_version!r}")
        if not self.monitor_id or not self.event_id:
            raise ValueError("monitor_id and event_id must not be empty")
        if not isinstance(self.sequence, int) or isinstance(self.sequence, bool) or self.sequence < 1:
            raise ValueError("monitor request sequence must be a positive integer")
        if self.deadline_at is not None and self.deadline_at.tzinfo is None:
            raise ValueError("monitor request deadline_at must be timezone-aware")
        object.__setattr__(self, "observation", freeze_json(self.observation))

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "schema_version": self.schema_version,
            "monitor_id": self.monitor_id,
            "event_id": self.event_id,
            "sequence": self.sequence,
            "trace_id": self.trace_id,
            "decision": self.decision,
            "offline": self.offline,
            "deadline_at": self.deadline_at.isoformat() if self.deadline_at else None,
            "observation": thaw_json(self.observation),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MonitorRequest:
        deadline = data.get("deadline_at")
        return cls(
            schema_version=str(data.get("schema_version", "")),
            monitor_id=str(data["monitor_id"]),
            event_id=str(data["event_id"]),
            sequence=int(data["sequence"]),
            trace_id=_optional_str(data.get("trace_id")),
            decision=_strict_bool(data.get("decision", False), "decision"),
            offline=_strict_bool(data.get("offline", False), "offline"),
            deadline_at=(
                datetime.fromisoformat(str(deadline).replace("Z", "+00:00")) if deadline is not None else None
            ),
            observation=data.get("observation"),
        )


@dataclass(frozen=True, slots=True)
class MonitorResult:
    """Native oracle result before verdict normalization."""

    verdict: JSONValue
    diagnostics: Mapping[str, JSONValue] = field(default_factory=dict)
    replacement: JSONValue = None
    final: bool | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.diagnostics, Mapping):
            raise TypeError("monitor result diagnostics must be a mapping")
        if self.final is not None and not isinstance(self.final, bool):
            raise TypeError("monitor result final must be boolean or null")
        object.__setattr__(self, "verdict", freeze_json(self.verdict))
        object.__setattr__(self, "diagnostics", freeze_json(self.diagnostics))
        object.__setattr__(self, "replacement", freeze_json(self.replacement))


@dataclass(frozen=True, slots=True)
class MonitorResponse:
    """Auditable native and normalized contribution to one decision."""

    event_id: str
    monitor_id: str
    status: ResponseStatus
    verdict: CommonVerdict
    native_verdict: JSONValue = None
    diagnostics: Mapping[str, JSONValue] = field(default_factory=dict)
    replacement: JSONValue = None
    final: bool | None = None
    mandatory: bool = True
    priority: int = 0
    allowed_reactions: frozenset[Reaction] = field(default_factory=lambda: frozenset(Reaction))
    latency_ms: float = 0.0
    late: bool = False

    def __post_init__(self) -> None:
        if not self.event_id or not self.monitor_id:
            raise ValueError("response event_id and monitor_id must not be empty")
        if not isinstance(self.status, ResponseStatus) or not isinstance(self.verdict, CommonVerdict):
            raise TypeError("response status and verdict must use their enum types")
        if not isinstance(self.diagnostics, Mapping):
            raise TypeError("response diagnostics must be a mapping")
        if not all(isinstance(item, Reaction) for item in self.allowed_reactions):
            raise TypeError("allowed_reactions must contain Reaction values")
        if self.final is not None and not isinstance(self.final, bool):
            raise TypeError("response final must be boolean or null")
        if self.latency_ms < 0:
            raise ValueError("response latency_ms must not be negative")
        object.__setattr__(self, "native_verdict", freeze_json(self.native_verdict))
        object.__setattr__(self, "diagnostics", freeze_json(self.diagnostics))
        object.__setattr__(self, "replacement", freeze_json(self.replacement))

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "schema_version": MONITOR_RESPONSE_SCHEMA,
            "event_id": self.event_id,
            "monitor_id": self.monitor_id,
            "status": self.status.value,
            "verdict": self.verdict.value,
            "native_verdict": thaw_json(self.native_verdict),
            "diagnostics": thaw_json(self.diagnostics),
            "replacement": thaw_json(self.replacement),
            "final": self.final,
            "mandatory": self.mandatory,
            "priority": self.priority,
            "allowed_reactions": sorted(item.value for item in self.allowed_reactions),
            "latency_ms": self.latency_ms,
            "late": self.late,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MonitorResponse:
        schema = str(data.get("schema_version", ""))
        if schema != MONITOR_RESPONSE_SCHEMA:
            raise ValueError(f"unsupported monitor response schema: {schema!r}")
        return cls(
            event_id=str(data["event_id"]),
            monitor_id=str(data["monitor_id"]),
            status=ResponseStatus(str(data["status"])),
            verdict=CommonVerdict(str(data["verdict"])),
            native_verdict=data.get("native_verdict"),
            diagnostics=_mapping(data.get("diagnostics", {}), "diagnostics"),
            replacement=data.get("replacement"),
            final=_optional_bool(data.get("final"), "final"),
            mandatory=_strict_bool(data.get("mandatory", True), "mandatory"),
            priority=int(data.get("priority", 0)),
            allowed_reactions=frozenset(Reaction(str(item)) for item in data.get("allowed_reactions", ())),
            latency_ms=float(data.get("latency_ms", 0.0)),
            late=_strict_bool(data.get("late", False), "late"),
        )


@dataclass(frozen=True, slots=True)
class Decision:
    """Finalized, backend-neutral policy decision for one event."""

    event_id: str
    reaction: Reaction
    responses: tuple[MonitorResponse, ...]
    reason: str
    replacement: JSONValue = None
    selected_at: datetime = field(default_factory=utc_now)
    deadline_exceeded: bool = False

    def __post_init__(self) -> None:
        if not self.event_id or not self.reason:
            raise ValueError("decision event_id and reason must not be empty")
        if not isinstance(self.reaction, Reaction):
            raise TypeError("decision reaction must be Reaction")
        monitor_ids = [response.monitor_id for response in self.responses]
        if len(set(monitor_ids)) != len(monitor_ids):
            raise ValueError("decision contains duplicate monitor responses")
        if any(response.event_id != self.event_id for response in self.responses):
            raise ValueError("decision response references a different event")
        if self.selected_at.tzinfo is None:
            raise ValueError("decision selected_at must be timezone-aware")
        if self.reaction is Reaction.REPLACE and self.replacement is None:
            raise ValueError("replace decisions require a replacement payload")
        object.__setattr__(self, "replacement", freeze_json(self.replacement))

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "event_id": self.event_id,
            "reaction": self.reaction.value,
            "responses": [response.to_dict() for response in self.responses],
            "reason": self.reason,
            "replacement": thaw_json(self.replacement),
            "selected_at": self.selected_at.isoformat(),
            "deadline_exceeded": self.deadline_exceeded,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Decision:
        responses = data.get("responses", ())
        if not isinstance(responses, Sequence) or isinstance(responses, (str, bytes)):
            raise TypeError("decision responses must be an array")
        return cls(
            event_id=str(data["event_id"]),
            reaction=Reaction(str(data["reaction"])),
            responses=tuple(
                MonitorResponse.from_dict(_mapping(item, "decision response")) for item in responses
            ),
            reason=str(data["reason"]),
            replacement=data.get("replacement"),
            selected_at=datetime.fromisoformat(str(data["selected_at"]).replace("Z", "+00:00")),
            deadline_exceeded=_strict_bool(
                data.get("deadline_exceeded", False),
                "deadline_exceeded",
            ),
        )


@dataclass(frozen=True, slots=True)
class InterventionOutcome:
    """Result of an adapter translating and applying one reaction."""

    event_id: str
    reaction: Reaction
    success: bool
    adapter_id: str
    details: Mapping[str, JSONValue] = field(default_factory=dict)
    error: str | None = None
    applied_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if not self.event_id or not self.adapter_id:
            raise ValueError("intervention event_id and adapter_id must not be empty")
        if not isinstance(self.reaction, Reaction):
            raise TypeError("intervention reaction must be Reaction")
        if not isinstance(self.details, Mapping):
            raise TypeError("intervention details must be a mapping")
        if self.applied_at.tzinfo is None:
            raise ValueError("intervention applied_at must be timezone-aware")
        object.__setattr__(self, "details", freeze_json(self.details))

    def to_dict(self) -> dict[str, JSONValue]:
        return {
            "event_id": self.event_id,
            "reaction": self.reaction.value,
            "success": self.success,
            "adapter_id": self.adapter_id,
            "details": thaw_json(self.details),
            "error": self.error,
            "applied_at": self.applied_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> InterventionOutcome:
        return cls(
            event_id=str(data["event_id"]),
            reaction=Reaction(str(data["reaction"])),
            success=_strict_bool(data["success"], "success"),
            adapter_id=str(data["adapter_id"]),
            details=_mapping(data.get("details", {}), "details"),
            error=_optional_str(data.get("error")),
            applied_at=datetime.fromisoformat(str(data["applied_at"]).replace("Z", "+00:00")),
        )


def canonical_json(value: Any) -> str:
    """Stable JSON used by hashing, logs, and protocol fixtures."""

    return json.dumps(thaw_json(value), ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{label} must be a mapping")
    return value


def _optional_str(value: Any) -> str | None:
    return None if value is None else str(value)


def _strict_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{label} must be boolean")
    return value


def _optional_bool(value: Any, label: str) -> bool | None:
    if value is None:
        return None
    return _strict_bool(value, label)
