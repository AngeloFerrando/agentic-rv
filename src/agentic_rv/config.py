"""Strict, versioned deployment configuration models.

The configuration layer deliberately performs no implicit conversions.  A YAML
string such as ``"false"`` is not a boolean, numeric strings are not numbers, and
environment variables are read only through an explicit ``{"$env": "NAME"}``
reference.  This keeps validation deterministic across YAML, JSON, and TOML.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeAlias
from urllib.parse import urlparse

from agentic_rv.errors import ConfigurationError
from agentic_rv.models import (
    CommonVerdict,
    FailureMode,
    JSONValue,
    MonitorMode,
    Reaction,
    canonical_json,
    freeze_json,
    thaw_json,
)
from agentic_rv.policy import PolicyConfig, PolicyStrategy

DEPLOYMENT_SCHEMA = "agentic-rv.deployment/v1"
"""The only deployment document version understood by this release."""

DEFAULT_PROJECTION_INCLUDE = (
    "event_id",
    "sequence",
    "kind",
    "phase",
    "classification",
    "scope.trace_id",
    "scope.run_id",
)

_ENV_KEY = "$env"
_JSONScalar: TypeAlias = None | bool | int | float | str


class ConfigPath:
    """Immutable formatter for precise locations in a deployment document."""

    __slots__ = ("_value",)

    def __init__(self, value: str = "$") -> None:
        self._value = value

    def key(self, name: str) -> ConfigPath:
        if self._value == "$":
            return ConfigPath(name)
        return ConfigPath(f"{self._value}.{name}")

    def index(self, index: int) -> ConfigPath:
        return ConfigPath(f"{self._value}[{index}]")

    def __str__(self) -> str:
        return self._value


def _error(path: ConfigPath, message: str) -> ConfigurationError:
    return ConfigurationError(f"{path}: {message}")


@dataclass(frozen=True, slots=True)
class EnvironmentValue:
    """An explicit environment-backed value.

    ``prefix`` and ``suffix`` make common secret headers possible without
    interpolating arbitrary configuration strings.
    """

    variable: str
    prefix: str = ""
    suffix: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.variable, str) or not self.variable.strip():
            raise ConfigurationError("$env: environment variable name must not be empty")
        if not isinstance(self.prefix, str) or not isinstance(self.suffix, str):
            raise ConfigurationError("$env: prefix and suffix must be strings")

    def resolve(self, environ: Mapping[str, str], *, path: str = "$env") -> str:
        if self.variable not in environ:
            raise ConfigurationError(f"{path}: environment variable {self.variable!r} is not set")
        value = environ[self.variable]
        if not isinstance(value, str):
            raise ConfigurationError(f"{path}: environment variable {self.variable!r} must contain a string")
        return f"{self.prefix}{value}{self.suffix}"

    def to_dict(self) -> dict[str, str]:
        result = {_ENV_KEY: self.variable}
        if self.prefix:
            result["prefix"] = self.prefix
        if self.suffix:
            result["suffix"] = self.suffix
        return result


ConfigValue: TypeAlias = (
    _JSONScalar | EnvironmentValue | tuple["ConfigValue", ...] | Mapping[str, "ConfigValue"]
)


@dataclass(frozen=True, slots=True)
class TraceSpec:
    """JSONL audit trace settings."""

    enabled: bool = False
    path: str | None = None
    flush_each_record: bool = True

    def __post_init__(self) -> None:
        if self.enabled and self.path is None:
            raise ConfigurationError("runtime.trace.path: required when tracing is enabled")
        if not self.enabled and self.path is not None:
            raise ConfigurationError(
                "runtime.trace.path: remove the path or set runtime.trace.enabled to true"
            )
        if self.path is not None and not self.path.strip():
            raise ConfigurationError("runtime.trace.path: must not be empty")

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "enabled": self.enabled,
            "flush_each_record": self.flush_each_record,
        }
        if self.path is not None:
            result["path"] = self.path
        return result


@dataclass(frozen=True, slots=True)
class PolicySpec:
    """Declarative counterpart of :class:`agentic_rv.policy.PolicyConfig`."""

    strategy: PolicyStrategy = PolicyStrategy.DENY_OVERRIDES
    failure_mode: FailureMode = FailureMode.CLOSED
    reject_reaction: Reaction = Reaction.BLOCK
    optional_reject_reaction: Reaction = Reaction.LOG
    observe_reaction: Reaction = Reaction.LOG
    permit_reaction: Reaction = Reaction.ALLOW
    unsupported_fallback: Reaction = Reaction.ESCALATE
    posthoc_reject_reaction: Reaction = Reaction.ESCALATE
    posthoc_error_reaction: Reaction = Reaction.LOG
    allow_replacement_proposals: bool = False
    replacement_validator: str | None = None

    def __post_init__(self) -> None:
        if self.replacement_validator is not None and not self.replacement_validator.strip():
            raise ConfigurationError("runtime.policy.replacement_validator: must not be empty")

    def runtime_config(self) -> PolicyConfig:
        return PolicyConfig(
            strategy=self.strategy,
            failure_mode=self.failure_mode,
            reject_reaction=self.reject_reaction,
            optional_reject_reaction=self.optional_reject_reaction,
            observe_reaction=self.observe_reaction,
            permit_reaction=self.permit_reaction,
            unsupported_fallback=self.unsupported_fallback,
            posthoc_reject_reaction=self.posthoc_reject_reaction,
            posthoc_error_reaction=self.posthoc_error_reaction,
            allow_replacement_proposals=self.allow_replacement_proposals,
        )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "strategy": self.strategy.value,
            "failure_mode": self.failure_mode.value,
            "reject_reaction": self.reject_reaction.value,
            "optional_reject_reaction": self.optional_reject_reaction.value,
            "observe_reaction": self.observe_reaction.value,
            "permit_reaction": self.permit_reaction.value,
            "unsupported_fallback": self.unsupported_fallback.value,
            "posthoc_reject_reaction": self.posthoc_reject_reaction.value,
            "posthoc_error_reaction": self.posthoc_error_reaction.value,
            "allow_replacement_proposals": self.allow_replacement_proposals,
        }
        if self.replacement_validator is not None:
            result["replacement_validator"] = self.replacement_validator
        return result


@dataclass(frozen=True, slots=True)
class RuntimeSpec:
    """Runtime-wide trace and arbitration settings."""

    trace: TraceSpec = field(default_factory=TraceSpec)
    policy: PolicySpec = field(default_factory=PolicySpec)
    advisory_handler: str | None = None

    def __post_init__(self) -> None:
        if self.advisory_handler is not None and not self.advisory_handler.strip():
            raise ConfigurationError("runtime.advisory_handler: must not be empty")

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "trace": self.trace.to_dict(),
            "policy": self.policy.to_dict(),
        }
        if self.advisory_handler is not None:
            result["advisory_handler"] = self.advisory_handler
        return result


@dataclass(frozen=True, slots=True)
class ProjectionSpec:
    """Per-monitor field selection and redaction."""

    include: tuple[str, ...] = DEFAULT_PROJECTION_INCLUDE
    exclude: tuple[str, ...] = ()
    redact: tuple[tuple[str, str], ...] = ()
    allow_all: bool = False
    mask: str = "***"

    def __post_init__(self) -> None:
        if self.allow_all and self.include:
            raise ConfigurationError("projection.include: must be empty when projection.allow_all is true")
        if not self.allow_all and not self.include:
            raise ConfigurationError(
                "projection.include: at least one path is required unless allow_all is true"
            )
        invalid = sorted({strategy for _, strategy in self.redact} - {"drop", "mask", "hash"})
        if invalid:
            raise ConfigurationError(
                f"projection.redact: unknown strategies {invalid}; expected drop, mask, or hash"
            )
        for path in (*self.include, *self.exclude, *(item[0] for item in self.redact)):
            _validate_projection_path(path, "projection")

    def to_dict(self) -> dict[str, Any]:
        return {
            "include": list(self.include),
            "exclude": list(self.exclude),
            "redact": dict(self.redact),
            "allow_all": self.allow_all,
            "mask": self.mask,
        }


@dataclass(frozen=True, slots=True)
class CommonNormalizerSpec:
    """Require a monitor to return a common verdict directly."""

    type: str = field(default="common", init=False)

    def to_dict(self) -> dict[str, str]:
        return {"type": self.type}


@dataclass(frozen=True, slots=True)
class MappingNormalizerSpec:
    """Map native scalar verdicts into the common verdict domain."""

    mapping: tuple[tuple[JSONValue, CommonVerdict], ...]
    type: str = field(default="mapping", init=False)

    def __post_init__(self) -> None:
        if not self.mapping:
            raise ConfigurationError("normalizer.mapping: must not be empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "entries": [
                {
                    "native": thaw_json(native),
                    "verdict": verdict.value,
                }
                for native, verdict in self.mapping
            ],
        }


@dataclass(frozen=True, slots=True)
class ThresholdNormalizerSpec:
    """Interpret a numeric verdict as a risk score."""

    reject_at: float
    inconclusive_at: float
    type: str = field(default="threshold", init=False)

    def __post_init__(self) -> None:
        if not math.isfinite(self.reject_at) or not math.isfinite(self.inconclusive_at):
            raise ConfigurationError("normalizer: thresholds must be finite")
        if self.inconclusive_at > self.reject_at:
            raise ConfigurationError("normalizer.inconclusive_at: must not exceed normalizer.reject_at")

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "reject_at": self.reject_at,
            "inconclusive_at": self.inconclusive_at,
        }


NormalizerSpec: TypeAlias = CommonNormalizerSpec | MappingNormalizerSpec | ThresholdNormalizerSpec


@dataclass(frozen=True, slots=True)
class PythonMonitorSpec:
    """A monitor produced by a user-supplied, zero-side-effect import target."""

    factory: str
    kwargs: Mapping[str, ConfigValue] = field(default_factory=dict)
    type: str = field(default="python", init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.factory, str) or not self.factory.strip():
            raise ConfigurationError("implementation.factory: must not be empty")
        if any(not isinstance(key, str) for key in self.kwargs):
            raise ConfigurationError("implementation.kwargs: keys must be strings")

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "factory": self.factory,
            "kwargs": _config_to_plain(self.kwargs),
        }


@dataclass(frozen=True, slots=True)
class HTTPMonitorSpec:
    """Settings for the versioned JSON-over-HTTP monitor protocol."""

    url: str
    headers: Mapping[str, str | EnvironmentValue] = field(default_factory=dict)
    timeout_seconds: float = 5.0
    retries: int = 0
    retry_backoff_seconds: float = 0.1
    verify_tls: bool = True
    allow_insecure_http: bool = False
    max_response_bytes: int = 1_048_576
    type: str = field(default="http", init=False)

    def __post_init__(self) -> None:
        parsed = urlparse(self.url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ConfigurationError("implementation.url: must be an absolute http:// or https:// URL")
        if parsed.scheme == "http" and not self.allow_insecure_http:
            raise ConfigurationError("implementation.url: plain HTTP requires allow_insecure_http: true")
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ConfigurationError("implementation.timeout_seconds: must be positive and finite")
        if self.retries < 0:
            raise ConfigurationError("implementation.retries: must not be negative")
        if not math.isfinite(self.retry_backoff_seconds) or self.retry_backoff_seconds < 0:
            raise ConfigurationError("implementation.retry_backoff_seconds: must be non-negative and finite")
        if self.max_response_bytes < 1:
            raise ConfigurationError("implementation.max_response_bytes: must be positive")

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "url": self.url,
            "headers": {
                key: value.to_dict() if isinstance(value, EnvironmentValue) else value
                for key, value in self.headers.items()
            },
            "timeout_seconds": self.timeout_seconds,
            "retries": self.retries,
            "retry_backoff_seconds": self.retry_backoff_seconds,
            "verify_tls": self.verify_tls,
            "allow_insecure_http": self.allow_insecure_http,
            "max_response_bytes": self.max_response_bytes,
        }


MonitorImplementationSpec: TypeAlias = PythonMonitorSpec | HTTPMonitorSpec


@dataclass(frozen=True, slots=True)
class MonitorSpec:
    """A complete, formalism-independent monitor registration."""

    monitor_id: str
    implementation: MonitorImplementationSpec
    subscriptions: tuple[str, ...]
    projection: ProjectionSpec = field(default_factory=ProjectionSpec)
    abstraction: str | None = None
    normalizer: NormalizerSpec = field(default_factory=CommonNormalizerSpec)
    mode: MonitorMode = MonitorMode.SYNCHRONOUS
    mandatory: bool = True
    deadline_ms: int | None = None
    priority: int = 0
    allowed_reactions: frozenset[Reaction] = field(default_factory=lambda: frozenset(Reaction))
    input_domain: str = "structured"
    queue_size: int = 0

    def __post_init__(self) -> None:
        if not self.monitor_id.strip():
            raise ConfigurationError("monitor.id: must not be empty")
        if not self.subscriptions:
            raise ConfigurationError(f"monitor {self.monitor_id!r}: at least one subscription is required")
        if self.deadline_ms is not None and self.deadline_ms <= 0:
            raise ConfigurationError(f"monitor {self.monitor_id!r}.deadline_ms: must be positive")
        if self.queue_size < 0:
            raise ConfigurationError(f"monitor {self.monitor_id!r}.queue_size: must not be negative")
        if not self.input_domain.strip():
            raise ConfigurationError(f"monitor {self.monitor_id!r}.input_domain: must not be empty")
        if self.abstraction is not None and not self.abstraction.strip():
            raise ConfigurationError(f"monitor {self.monitor_id!r}.abstraction: must not be empty")

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": self.monitor_id,
            "implementation": self.implementation.to_dict(),
            "subscriptions": list(self.subscriptions),
            "projection": self.projection.to_dict(),
            "normalizer": self.normalizer.to_dict(),
            "mode": self.mode.value,
            "mandatory": self.mandatory,
            "priority": self.priority,
            "allowed_reactions": sorted(item.value for item in self.allowed_reactions),
            "input_domain": self.input_domain,
            "queue_size": self.queue_size,
        }
        if self.abstraction is not None:
            result["abstraction"] = self.abstraction
        if self.deadline_ms is not None:
            result["deadline_ms"] = self.deadline_ms
        return result


@dataclass(frozen=True, slots=True)
class LangGraphAdapterSpec:
    """LangGraph callback adapter settings."""

    enabled: bool = False
    adapter_id: str | None = None
    decision_timeout_ms: int = 1000

    def __post_init__(self) -> None:
        _validate_adapter_common("adapters.langgraph", self.adapter_id, self.decision_timeout_ms)

    def to_dict(self) -> dict[str, Any]:
        return _adapter_common_to_dict(self.enabled, self.adapter_id, self.decision_timeout_ms)


@dataclass(frozen=True, slots=True)
class ProtocolAdapterSpec:
    """Shared MCP/A2A interposition settings."""

    enabled: bool = False
    adapter_id: str | None = None
    decision_timeout_ms: int = 1000
    interpose: bool | None = None
    mode: str | None = None

    def __post_init__(self) -> None:
        _validate_adapter_common("adapter", self.adapter_id, self.decision_timeout_ms)
        if self.mode not in {None, "interposing", "passive"}:
            raise ConfigurationError("adapter.mode: expected 'interposing' or 'passive'")
        if self.interpose is not None and self.mode is not None:
            expected = self.mode == "interposing"
            if self.interpose is not expected:
                raise ConfigurationError(
                    "adapter.interpose: contradicts the explicitly configured adapter.mode"
                )

    def constructor_kwargs(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "adapter_id": self.adapter_id,
            "decision_timeout_ms": self.decision_timeout_ms,
        }
        if self.interpose is not None:
            result["interpose"] = self.interpose
        if self.mode is not None:
            result["mode"] = self.mode
        return result

    def to_dict(self) -> dict[str, Any]:
        result = _adapter_common_to_dict(self.enabled, self.adapter_id, self.decision_timeout_ms)
        if self.interpose is not None:
            result["interpose"] = self.interpose
        if self.mode is not None:
            result["mode"] = self.mode
        return result


@dataclass(frozen=True, slots=True)
class CustomAdapterSpec:
    """User adapter constructed from an importable class or factory."""

    adapter_id: str
    factory: str
    kwargs: Mapping[str, ConfigValue] = field(default_factory=dict)
    enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.adapter_id, str) or not self.adapter_id.strip():
            raise ConfigurationError("custom adapter id must not be empty")
        if self.adapter_id in {"langgraph", "mcp", "a2a"}:
            raise ConfigurationError(f"custom adapter id {self.adapter_id!r} is reserved")
        if not isinstance(self.factory, str) or not self.factory.strip():
            raise ConfigurationError(f"custom adapter {self.adapter_id!r} factory must not be empty")
        if not isinstance(self.kwargs, Mapping) or any(not isinstance(key, str) for key in self.kwargs):
            raise ConfigurationError(f"custom adapter {self.adapter_id!r} kwargs must have string keys")
        if "runtime" in self.kwargs:
            raise ConfigurationError(f"custom adapter {self.adapter_id!r} kwargs must not override runtime")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.adapter_id,
            "factory": self.factory,
            "kwargs": _config_to_plain(self.kwargs),
            "enabled": self.enabled,
        }


@dataclass(frozen=True, slots=True)
class AdaptersSpec:
    """Built-in and user-supplied adapters in this deployment."""

    langgraph: LangGraphAdapterSpec = field(default_factory=LangGraphAdapterSpec)
    mcp: ProtocolAdapterSpec = field(default_factory=ProtocolAdapterSpec)
    a2a: ProtocolAdapterSpec = field(default_factory=ProtocolAdapterSpec)
    custom: tuple[CustomAdapterSpec, ...] = ()

    def __post_init__(self) -> None:
        identifiers = [adapter.adapter_id for adapter in self.custom]
        duplicates = sorted(
            identifier for identifier in set(identifiers) if identifiers.count(identifier) > 1
        )
        if duplicates:
            raise ConfigurationError(
                "adapters.custom: duplicate adapter ids: " + ", ".join(repr(item) for item in duplicates)
            )
        object.__setattr__(self, "custom", tuple(self.custom))

    def to_dict(self) -> dict[str, Any]:
        return {
            "langgraph": self.langgraph.to_dict(),
            "mcp": self.mcp.to_dict(),
            "a2a": self.a2a.to_dict(),
            "custom": [adapter.to_dict() for adapter in self.custom],
        }


@dataclass(frozen=True, slots=True)
class DeploymentSpec:
    """Top-level, immutable deployment specification."""

    schema_version: str = DEPLOYMENT_SCHEMA
    runtime: RuntimeSpec = field(default_factory=RuntimeSpec)
    monitors: tuple[MonitorSpec, ...] = ()
    adapters: AdaptersSpec = field(default_factory=AdaptersSpec)
    source_path: str | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.schema_version != DEPLOYMENT_SCHEMA:
            raise ConfigurationError(
                f"schema_version: unsupported value {self.schema_version!r}; expected {DEPLOYMENT_SCHEMA!r}"
            )
        identifiers = [monitor.monitor_id for monitor in self.monitors]
        duplicates = sorted(
            identifier for identifier in set(identifiers) if identifiers.count(identifier) > 1
        )
        if duplicates:
            raise ConfigurationError(
                f"monitors: duplicate monitor ids: {', '.join(repr(item) for item in duplicates)}"
            )

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any],
        *,
        source_path: str | None = None,
    ) -> DeploymentSpec:
        root = ConfigPath()
        mapping = _mapping(data, root)
        _known_keys(mapping, {"schema_version", "runtime", "monitors", "adapters"}, root)
        version = _required_string(mapping, "schema_version", root)
        if version != DEPLOYMENT_SCHEMA:
            raise _error(
                root.key("schema_version"),
                f"unsupported value {version!r}; expected {DEPLOYMENT_SCHEMA!r}",
            )

        runtime = _parse_runtime(mapping.get("runtime", {}), root.key("runtime"))
        monitors = _parse_monitors(mapping.get("monitors", []), root.key("monitors"))
        adapters = _parse_adapters(mapping.get("adapters", {}), root.key("adapters"))
        return cls(
            schema_version=version,
            runtime=runtime,
            monitors=monitors,
            adapters=adapters,
            source_path=source_path,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "runtime": self.runtime.to_dict(),
            "monitors": [monitor.to_dict() for monitor in self.monitors],
            "adapters": self.adapters.to_dict(),
        }


def _parse_runtime(value: Any, path: ConfigPath) -> RuntimeSpec:
    mapping = _mapping(value, path)
    _known_keys(mapping, {"trace", "policy", "advisory_handler"}, path)
    return RuntimeSpec(
        trace=_parse_trace(mapping.get("trace", {}), path.key("trace")),
        policy=_parse_policy(mapping.get("policy", {}), path.key("policy")),
        advisory_handler=_optional_nullable_string(
            mapping,
            "advisory_handler",
            path,
            default=None,
        ),
    )


def _parse_trace(value: Any, path: ConfigPath) -> TraceSpec:
    mapping = _mapping(value, path)
    _known_keys(mapping, {"enabled", "path", "flush_each_record"}, path)
    enabled = _optional_bool(mapping, "enabled", path, default=False)
    trace_path = _optional_nullable_string(mapping, "path", path, default=None)
    flush = _optional_bool(mapping, "flush_each_record", path, default=True)
    try:
        return TraceSpec(enabled=enabled, path=trace_path, flush_each_record=flush)
    except ConfigurationError as exc:
        raise _repath_error(exc, path) from exc


def _parse_policy(value: Any, path: ConfigPath) -> PolicySpec:
    mapping = _mapping(value, path)
    keys = {
        "strategy",
        "failure_mode",
        "reject_reaction",
        "optional_reject_reaction",
        "observe_reaction",
        "permit_reaction",
        "unsupported_fallback",
        "posthoc_reject_reaction",
        "posthoc_error_reaction",
        "allow_replacement_proposals",
        "replacement_validator",
    }
    _known_keys(mapping, keys, path)
    return PolicySpec(
        strategy=_enum(
            mapping.get("strategy", PolicyStrategy.DENY_OVERRIDES.value),
            PolicyStrategy,
            path.key("strategy"),
        ),
        failure_mode=_enum(
            mapping.get("failure_mode", FailureMode.CLOSED.value),
            FailureMode,
            path.key("failure_mode"),
        ),
        reject_reaction=_enum(
            mapping.get("reject_reaction", Reaction.BLOCK.value),
            Reaction,
            path.key("reject_reaction"),
        ),
        optional_reject_reaction=_enum(
            mapping.get("optional_reject_reaction", Reaction.LOG.value),
            Reaction,
            path.key("optional_reject_reaction"),
        ),
        observe_reaction=_enum(
            mapping.get("observe_reaction", Reaction.LOG.value),
            Reaction,
            path.key("observe_reaction"),
        ),
        permit_reaction=_enum(
            mapping.get("permit_reaction", Reaction.ALLOW.value),
            Reaction,
            path.key("permit_reaction"),
        ),
        unsupported_fallback=_enum(
            mapping.get("unsupported_fallback", Reaction.ESCALATE.value),
            Reaction,
            path.key("unsupported_fallback"),
        ),
        posthoc_reject_reaction=_enum(
            mapping.get("posthoc_reject_reaction", Reaction.ESCALATE.value),
            Reaction,
            path.key("posthoc_reject_reaction"),
        ),
        posthoc_error_reaction=_enum(
            mapping.get("posthoc_error_reaction", Reaction.LOG.value),
            Reaction,
            path.key("posthoc_error_reaction"),
        ),
        allow_replacement_proposals=_optional_bool(
            mapping, "allow_replacement_proposals", path, default=False
        ),
        replacement_validator=_optional_nullable_string(mapping, "replacement_validator", path, default=None),
    )


def _parse_monitors(value: Any, path: ConfigPath) -> tuple[MonitorSpec, ...]:
    items = _list(value, path)
    monitors: list[MonitorSpec] = []
    seen: dict[str, int] = {}
    for index, item in enumerate(items):
        item_path = path.index(index)
        monitor = _parse_monitor(item, item_path)
        if monitor.monitor_id in seen:
            first = seen[monitor.monitor_id]
            raise _error(
                item_path.key("id"),
                f"duplicate monitor id {monitor.monitor_id!r}; first declared at {path.index(first)}.id",
            )
        seen[monitor.monitor_id] = index
        monitors.append(monitor)
    return tuple(monitors)


def _parse_monitor(value: Any, path: ConfigPath) -> MonitorSpec:
    mapping = _mapping(value, path)
    keys = {
        "id",
        "implementation",
        "subscriptions",
        "projection",
        "abstraction",
        "normalizer",
        "mode",
        "mandatory",
        "deadline_ms",
        "priority",
        "allowed_reactions",
        "input_domain",
        "queue_size",
    }
    _known_keys(mapping, keys, path)
    monitor_id = _required_string(mapping, "id", path)
    implementation = _parse_implementation(
        _required(mapping, "implementation", path), path.key("implementation")
    )
    subscriptions = _string_tuple(_required(mapping, "subscriptions", path), path.key("subscriptions"))
    if not subscriptions:
        raise _error(path.key("subscriptions"), "must contain at least one pattern")
    _reject_duplicates(subscriptions, path.key("subscriptions"))

    projection = _parse_projection(mapping.get("projection", {}), path.key("projection"))
    abstraction = _optional_nullable_string(mapping, "abstraction", path, default=None)
    normalizer = _parse_normalizer(mapping.get("normalizer", {"type": "common"}), path.key("normalizer"))
    allowed_value = mapping.get("allowed_reactions", [reaction.value for reaction in Reaction])
    allowed_items = _list(allowed_value, path.key("allowed_reactions"))
    allowed: list[Reaction] = []
    for index, item in enumerate(allowed_items):
        allowed.append(_enum(item, Reaction, path.key("allowed_reactions").index(index)))
    _reject_duplicates(tuple(item.value for item in allowed), path.key("allowed_reactions"))

    deadline = _optional_nullable_int(mapping, "deadline_ms", path, default=None)
    if deadline is not None and deadline <= 0:
        raise _error(path.key("deadline_ms"), "must be positive")
    queue_size = _optional_int(mapping, "queue_size", path, default=0)
    if queue_size < 0:
        raise _error(path.key("queue_size"), "must not be negative")

    return MonitorSpec(
        monitor_id=monitor_id,
        implementation=implementation,
        subscriptions=subscriptions,
        projection=projection,
        abstraction=abstraction,
        normalizer=normalizer,
        mode=_enum(
            mapping.get("mode", MonitorMode.SYNCHRONOUS.value),
            MonitorMode,
            path.key("mode"),
        ),
        mandatory=_optional_bool(mapping, "mandatory", path, default=True),
        deadline_ms=deadline,
        priority=_optional_int(mapping, "priority", path, default=0),
        allowed_reactions=frozenset(allowed),
        input_domain=_optional_string(mapping, "input_domain", path, default="structured"),
        queue_size=queue_size,
    )


def _parse_projection(value: Any, path: ConfigPath) -> ProjectionSpec:
    mapping = _mapping(value, path)
    _known_keys(mapping, {"include", "exclude", "redact", "allow_all", "mask"}, path)
    allow_all = _optional_bool(mapping, "allow_all", path, default=False)
    default_include: tuple[str, ...] = () if allow_all else DEFAULT_PROJECTION_INCLUDE
    include = (
        _string_tuple(mapping["include"], path.key("include")) if "include" in mapping else default_include
    )
    exclude = _string_tuple(mapping["exclude"], path.key("exclude")) if "exclude" in mapping else ()
    _reject_duplicates(include, path.key("include"))
    _reject_duplicates(exclude, path.key("exclude"))
    for index, projection_path in enumerate(include):
        _validate_projection_path(projection_path, str(path.key("include").index(index)))
    for index, projection_path in enumerate(exclude):
        _validate_projection_path(projection_path, str(path.key("exclude").index(index)))

    redact_value = mapping.get("redact", {})
    redact_mapping = _mapping(redact_value, path.key("redact"))
    redact: list[tuple[str, str]] = []
    for key, strategy in redact_mapping.items():
        key_path = path.key("redact").key(key)
        if not key.strip():
            raise _error(key_path, "redaction path must not be empty")
        _validate_projection_path(key, str(key_path))
        strategy_value = _string(strategy, key_path)
        if strategy_value not in {"drop", "mask", "hash"}:
            raise _error(key_path, "expected one of: drop, hash, mask")
        redact.append((key, strategy_value))

    if allow_all and include:
        raise _error(path.key("include"), "must be empty when allow_all is true")
    if not allow_all and not include:
        raise _error(
            path.key("include"),
            "must contain at least one path unless allow_all is true",
        )
    return ProjectionSpec(
        include=include,
        exclude=exclude,
        redact=tuple(redact),
        allow_all=allow_all,
        mask=_optional_string(mapping, "mask", path, default="***"),
    )


def _parse_normalizer(value: Any, path: ConfigPath) -> NormalizerSpec:
    mapping = _mapping(value, path)
    normalizer_type = _required_string(mapping, "type", path)
    if normalizer_type == "common":
        _known_keys(mapping, {"type"}, path)
        return CommonNormalizerSpec()
    if normalizer_type == "mapping":
        _known_keys(mapping, {"type", "mapping", "entries"}, path)
        has_mapping = "mapping" in mapping
        has_entries = "entries" in mapping
        if has_mapping == has_entries:
            raise _error(
                path,
                "mapping normalizer requires exactly one of 'mapping' or 'entries'",
            )
        result: list[tuple[JSONValue, CommonVerdict]] = []
        locations: list[ConfigPath] = []
        if has_mapping:
            raw_mapping = _mapping(mapping["mapping"], path.key("mapping"))
            if not raw_mapping:
                raise _error(path.key("mapping"), "must not be empty")
            for native_key, common in raw_mapping.items():
                item_path = path.key("mapping").key(native_key)
                result.append(
                    (
                        freeze_json(native_key),
                        _enum(common, CommonVerdict, item_path),
                    )
                )
                locations.append(item_path)
        else:
            entries = _list(mapping["entries"], path.key("entries"))
            if not entries:
                raise _error(path.key("entries"), "must not be empty")
            for index, entry in enumerate(entries):
                entry_path = path.key("entries").index(index)
                entry_mapping = _mapping(entry, entry_path)
                _known_keys(entry_mapping, {"native", "verdict"}, entry_path)
                native_path = entry_path.key("native")
                native_value = _parse_json_value(
                    _required(entry_mapping, "native", entry_path),
                    native_path,
                )
                verdict = _enum(
                    _required(entry_mapping, "verdict", entry_path),
                    CommonVerdict,
                    entry_path.key("verdict"),
                )
                result.append((freeze_json(native_value), verdict))
                locations.append(native_path)
        seen_native: set[str] = set()
        for (configured_native, _), location in zip(result, locations, strict=True):
            signature = canonical_json(configured_native)
            if signature in seen_native:
                raise _error(location, "duplicate native verdict")
            seen_native.add(signature)
        return MappingNormalizerSpec(tuple(result))
    if normalizer_type == "threshold":
        _known_keys(mapping, {"type", "reject_at", "inconclusive_at"}, path)
        reject = _number(_required(mapping, "reject_at", path), path.key("reject_at"))
        inconclusive = _number(_required(mapping, "inconclusive_at", path), path.key("inconclusive_at"))
        if inconclusive > reject:
            raise _error(path.key("inconclusive_at"), "must not exceed reject_at")
        return ThresholdNormalizerSpec(reject_at=reject, inconclusive_at=inconclusive)
    raise _error(
        path.key("type"),
        f"unknown normalizer type {normalizer_type!r}; expected common, mapping, or threshold",
    )


def _parse_implementation(value: Any, path: ConfigPath) -> MonitorImplementationSpec:
    mapping = _mapping(value, path)
    implementation_type = _required_string(mapping, "type", path)
    if implementation_type == "python":
        _known_keys(mapping, {"type", "factory", "kwargs"}, path)
        factory = _required_string(mapping, "factory", path)
        kwargs_raw = mapping.get("kwargs", {})
        kwargs_mapping = _mapping(kwargs_raw, path.key("kwargs"))
        kwargs = {
            key: _parse_config_value(item, path.key("kwargs").key(key))
            for key, item in kwargs_mapping.items()
        }
        return PythonMonitorSpec(factory=factory, kwargs=kwargs)
    if implementation_type == "http":
        keys = {
            "type",
            "url",
            "headers",
            "timeout_seconds",
            "retries",
            "retry_backoff_seconds",
            "verify_tls",
            "allow_insecure_http",
            "max_response_bytes",
        }
        _known_keys(mapping, keys, path)
        headers_mapping = _mapping(mapping.get("headers", {}), path.key("headers"))
        headers: dict[str, str | EnvironmentValue] = {}
        for name, header_value in headers_mapping.items():
            header_path = path.key("headers").key(name)
            if not name.strip():
                raise _error(header_path, "header name must not be empty")
            if isinstance(header_value, str):
                headers[name] = header_value
            elif isinstance(header_value, Mapping):
                headers[name] = _parse_environment_value(header_value, header_path)
            else:
                raise _error(
                    header_path,
                    "expected a string or an explicit {$env: NAME} reference",
                )
        url = _required_string(mapping, "url", path)
        allow_insecure_http = _optional_bool(mapping, "allow_insecure_http", path, default=False)
        parsed_url = urlparse(url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
            raise _error(
                path.key("url"),
                "must be an absolute http:// or https:// URL",
            )
        if parsed_url.scheme == "http" and not allow_insecure_http:
            raise _error(
                path.key("url"),
                "plain HTTP requires allow_insecure_http: true",
            )
        timeout_seconds = _optional_number(mapping, "timeout_seconds", path, default=5.0)
        if timeout_seconds <= 0:
            raise _error(path.key("timeout_seconds"), "must be positive")
        retries = _optional_int(mapping, "retries", path, default=0)
        if retries < 0:
            raise _error(path.key("retries"), "must not be negative")
        retry_backoff_seconds = _optional_number(mapping, "retry_backoff_seconds", path, default=0.1)
        if retry_backoff_seconds < 0:
            raise _error(
                path.key("retry_backoff_seconds"),
                "must not be negative",
            )
        max_response_bytes = _optional_int(mapping, "max_response_bytes", path, default=1_048_576)
        if max_response_bytes < 1:
            raise _error(path.key("max_response_bytes"), "must be positive")
        return HTTPMonitorSpec(
            url=url,
            headers=headers,
            timeout_seconds=timeout_seconds,
            retries=retries,
            retry_backoff_seconds=retry_backoff_seconds,
            verify_tls=_optional_bool(mapping, "verify_tls", path, default=True),
            allow_insecure_http=allow_insecure_http,
            max_response_bytes=max_response_bytes,
        )
    raise _error(
        path.key("type"),
        f"unknown implementation type {implementation_type!r}; expected http or python",
    )


def _parse_adapters(value: Any, path: ConfigPath) -> AdaptersSpec:
    mapping = _mapping(value, path)
    _known_keys(mapping, {"langgraph", "mcp", "a2a", "custom"}, path)
    return AdaptersSpec(
        langgraph=_parse_langgraph_adapter(mapping.get("langgraph", {}), path.key("langgraph")),
        mcp=_parse_protocol_adapter(mapping.get("mcp", {}), path.key("mcp")),
        a2a=_parse_protocol_adapter(mapping.get("a2a", {}), path.key("a2a")),
        custom=_parse_custom_adapters(mapping.get("custom", []), path.key("custom")),
    )


def _parse_custom_adapters(
    value: Any,
    path: ConfigPath,
) -> tuple[CustomAdapterSpec, ...]:
    items = _list(value, path)
    adapters: list[CustomAdapterSpec] = []
    seen: dict[str, int] = {}
    for index, item in enumerate(items):
        item_path = path.index(index)
        mapping = _mapping(item, item_path)
        _known_keys(mapping, {"id", "factory", "kwargs", "enabled"}, item_path)
        adapter_id = _required_string(mapping, "id", item_path)
        if adapter_id in {"langgraph", "mcp", "a2a"}:
            raise _error(item_path.key("id"), f"adapter id {adapter_id!r} is reserved")
        if adapter_id in seen:
            first = seen[adapter_id]
            raise _error(
                item_path.key("id"),
                f"duplicate adapter id {adapter_id!r}; first declared at {path.index(first)}.id",
            )
        seen[adapter_id] = index
        kwargs_mapping = _mapping(mapping.get("kwargs", {}), item_path.key("kwargs"))
        if "runtime" in kwargs_mapping:
            raise _error(
                item_path.key("kwargs").key("runtime"),
                "reserved; the deployment injects runtime",
            )
        kwargs = {
            key: _parse_config_value(value, item_path.key("kwargs").key(key))
            for key, value in kwargs_mapping.items()
        }
        adapters.append(
            CustomAdapterSpec(
                adapter_id=adapter_id,
                factory=_required_string(mapping, "factory", item_path),
                kwargs=kwargs,
                enabled=_optional_bool(mapping, "enabled", item_path, default=True),
            )
        )
    return tuple(adapters)


def _parse_langgraph_adapter(value: Any, path: ConfigPath) -> LangGraphAdapterSpec:
    mapping = _mapping(value, path)
    _known_keys(mapping, {"enabled", "adapter_id", "decision_timeout_ms"}, path)
    adapter_id = _optional_nullable_string(mapping, "adapter_id", path, default=None)
    timeout = _optional_int(mapping, "decision_timeout_ms", path, default=1000)
    if timeout <= 0:
        raise _error(path.key("decision_timeout_ms"), "must be positive")
    if adapter_id is not None and not adapter_id.strip():
        raise _error(path.key("adapter_id"), "must not be empty")
    return LangGraphAdapterSpec(
        enabled=_optional_bool(mapping, "enabled", path, default=False),
        adapter_id=adapter_id,
        decision_timeout_ms=timeout,
    )


def _parse_protocol_adapter(value: Any, path: ConfigPath) -> ProtocolAdapterSpec:
    mapping = _mapping(value, path)
    keys = {
        "enabled",
        "adapter_id",
        "decision_timeout_ms",
        "interpose",
        "mode",
    }
    _known_keys(mapping, keys, path)
    adapter_id = _optional_nullable_string(mapping, "adapter_id", path, default=None)
    timeout = _optional_int(mapping, "decision_timeout_ms", path, default=1000)
    if timeout <= 0:
        raise _error(path.key("decision_timeout_ms"), "must be positive")
    if adapter_id is not None and not adapter_id.strip():
        raise _error(path.key("adapter_id"), "must not be empty")
    interpose = _optional_nullable_bool(mapping, "interpose", path, default=None)
    mode = _optional_nullable_string(mapping, "mode", path, default=None)
    if mode not in {None, "interposing", "passive"}:
        raise _error(path.key("mode"), "expected 'interposing' or 'passive'")
    if interpose is not None and mode is not None and interpose != (mode == "interposing"):
        raise _error(path.key("interpose"), f"contradicts mode {mode!r}")
    return ProtocolAdapterSpec(
        enabled=_optional_bool(mapping, "enabled", path, default=False),
        adapter_id=adapter_id,
        decision_timeout_ms=timeout,
        interpose=interpose,
        mode=mode,
    )


def _parse_environment_value(value: Mapping[str, Any], path: ConfigPath) -> EnvironmentValue:
    mapping = _mapping(value, path)
    _known_keys(mapping, {_ENV_KEY, "prefix", "suffix"}, path)
    variable = _required_string(mapping, _ENV_KEY, path)
    if not variable.strip():
        raise _error(path.key(_ENV_KEY), "environment variable name must not be empty")
    return EnvironmentValue(
        variable=variable,
        prefix=_optional_string(mapping, "prefix", path, default=""),
        suffix=_optional_string(mapping, "suffix", path, default=""),
    )


def _parse_json_value(value: Any, path: ConfigPath) -> JSONValue:
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _error(path, "numbers must be finite")
        return value
    if isinstance(value, list):
        return tuple(_parse_json_value(item, path.index(index)) for index, item in enumerate(value))
    if isinstance(value, Mapping):
        mapping = _mapping(value, path)
        return {key: _parse_json_value(item, path.key(key)) for key, item in mapping.items()}
    raise _error(
        path,
        f"expected a JSON-compatible value, got {type(value).__name__}",
    )


def _parse_config_value(value: Any, path: ConfigPath) -> ConfigValue:
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _error(path, "numbers must be finite")
        return value
    if isinstance(value, list):
        return tuple(_parse_config_value(item, path.index(index)) for index, item in enumerate(value))
    if isinstance(value, Mapping):
        if _ENV_KEY in value:
            return _parse_environment_value(value, path)
        mapping = _mapping(value, path)
        return {key: _parse_config_value(item, path.key(key)) for key, item in mapping.items()}
    raise _error(
        path,
        f"expected a JSON-compatible value or explicit {{$env: NAME}} reference, got {type(value).__name__}",
    )


def _config_to_plain(value: Any) -> Any:
    if isinstance(value, EnvironmentValue):
        return value.to_dict()
    if isinstance(value, Mapping):
        return {str(key): _config_to_plain(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [_config_to_plain(item) for item in value]
    return value


def _mapping(value: Any, path: ConfigPath) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _error(path, f"expected an object, got {type(value).__name__}")
    for key in value:
        if not isinstance(key, str):
            raise _error(path, f"object keys must be strings, got {key!r}")
    return value


def _list(value: Any, path: ConfigPath) -> list[Any]:
    if not isinstance(value, list):
        raise _error(path, f"expected an array, got {type(value).__name__}")
    return value


def _known_keys(
    mapping: Mapping[str, Any],
    allowed: set[str],
    path: ConfigPath,
) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        key = unknown[0]
        expected = ", ".join(sorted(allowed))
        raise _error(path.key(key), f"unknown key; expected one of: {expected}")


def _required(mapping: Mapping[str, Any], key: str, path: ConfigPath) -> Any:
    if key not in mapping:
        raise _error(path.key(key), "required key is missing")
    return mapping[key]


def _required_string(mapping: Mapping[str, Any], key: str, path: ConfigPath) -> str:
    value = _string(_required(mapping, key, path), path.key(key))
    if not value.strip():
        raise _error(path.key(key), "must not be empty")
    return value


def _string(value: Any, path: ConfigPath) -> str:
    if not isinstance(value, str):
        raise _error(path, f"expected a string, got {type(value).__name__}")
    return value


def _number(value: Any, path: ConfigPath) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _error(path, f"expected a number, got {type(value).__name__}")
    number = float(value)
    if not math.isfinite(number):
        raise _error(path, "must be finite")
    return number


def _optional_string(
    mapping: Mapping[str, Any],
    key: str,
    path: ConfigPath,
    *,
    default: str,
) -> str:
    if key not in mapping:
        return default
    return _string(mapping[key], path.key(key))


def _optional_nullable_string(
    mapping: Mapping[str, Any],
    key: str,
    path: ConfigPath,
    *,
    default: str | None,
) -> str | None:
    if key not in mapping:
        return default
    value = mapping[key]
    if value is None:
        return None
    return _string(value, path.key(key))


def _optional_bool(
    mapping: Mapping[str, Any],
    key: str,
    path: ConfigPath,
    *,
    default: bool,
) -> bool:
    if key not in mapping:
        return default
    value = mapping[key]
    if type(value) is not bool:
        raise _error(path.key(key), f"expected a boolean, got {type(value).__name__}")
    return value


def _optional_nullable_bool(
    mapping: Mapping[str, Any],
    key: str,
    path: ConfigPath,
    *,
    default: bool | None,
) -> bool | None:
    if key not in mapping:
        return default
    value = mapping[key]
    if value is None:
        return None
    if type(value) is not bool:
        raise _error(path.key(key), f"expected a boolean or null, got {type(value).__name__}")
    return value


def _optional_int(
    mapping: Mapping[str, Any],
    key: str,
    path: ConfigPath,
    *,
    default: int,
) -> int:
    if key not in mapping:
        return default
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise _error(path.key(key), f"expected an integer, got {type(value).__name__}")
    return value


def _optional_nullable_int(
    mapping: Mapping[str, Any],
    key: str,
    path: ConfigPath,
    *,
    default: int | None,
) -> int | None:
    if key not in mapping:
        return default
    value = mapping[key]
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _error(path.key(key), f"expected an integer or null, got {type(value).__name__}")
    return value


def _optional_number(
    mapping: Mapping[str, Any],
    key: str,
    path: ConfigPath,
    *,
    default: float,
) -> float:
    if key not in mapping:
        return default
    return _number(mapping[key], path.key(key))


def _string_tuple(value: Any, path: ConfigPath) -> tuple[str, ...]:
    items = _list(value, path)
    result: list[str] = []
    for index, item in enumerate(items):
        item_path = path.index(index)
        string = _string(item, item_path)
        if not string.strip():
            raise _error(item_path, "must not be empty")
        result.append(string)
    return tuple(result)


def _reject_duplicates(values: tuple[str, ...], path: ConfigPath) -> None:
    seen: set[str] = set()
    for index, value in enumerate(values):
        if value in seen:
            raise _error(path.index(index), f"duplicate value {value!r}")
        seen.add(value)


def _validate_projection_path(value: str, path: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{path}: projection paths must be non-empty strings")
    if any(not part for part in value.split(".")):
        raise ConfigurationError(f"{path}: invalid projection path {value!r}")


def _enum(value: Any, enum_type: type[Any], path: ConfigPath) -> Any:
    if not isinstance(value, str):
        raise _error(path, f"expected a string, got {type(value).__name__}")
    try:
        return enum_type(value)
    except ValueError as exc:
        choices = ", ".join(repr(item.value) for item in enum_type)
        raise _error(path, f"unknown value {value!r}; expected one of: {choices}") from exc


def _validate_adapter_common(
    path: str,
    adapter_id: str | None,
    decision_timeout_ms: int,
) -> None:
    if adapter_id is not None and not adapter_id.strip():
        raise ConfigurationError(f"{path}.adapter_id: must not be empty")
    if decision_timeout_ms <= 0:
        raise ConfigurationError(f"{path}.decision_timeout_ms: must be positive")


def _adapter_common_to_dict(
    enabled: bool,
    adapter_id: str | None,
    decision_timeout_ms: int,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "enabled": enabled,
        "decision_timeout_ms": decision_timeout_ms,
    }
    if adapter_id is not None:
        result["adapter_id"] = adapter_id
    return result


def _repath_error(exc: ConfigurationError, path: ConfigPath) -> ConfigurationError:
    message = str(exc)
    if message.startswith("runtime.trace."):
        message = message.removeprefix("runtime.trace.")
    return ConfigurationError(f"{path}.{message}")


__all__ = [
    "DEPLOYMENT_SCHEMA",
    "AdaptersSpec",
    "CommonNormalizerSpec",
    "ConfigPath",
    "CustomAdapterSpec",
    "DeploymentSpec",
    "EnvironmentValue",
    "HTTPMonitorSpec",
    "LangGraphAdapterSpec",
    "MappingNormalizerSpec",
    "MonitorImplementationSpec",
    "MonitorSpec",
    "NormalizerSpec",
    "PolicySpec",
    "ProjectionSpec",
    "ProtocolAdapterSpec",
    "PythonMonitorSpec",
    "RuntimeSpec",
    "ThresholdNormalizerSpec",
    "TraceSpec",
]
