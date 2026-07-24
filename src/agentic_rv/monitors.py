"""Monitor registration, verdict normalization, and external monitor clients."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from agentic_rv.errors import ProtocolError
from agentic_rv.models import (
    MONITOR_RESULT_SCHEMA,
    CommonVerdict,
    JSONValue,
    MonitorMode,
    MonitorRequest,
    MonitorResult,
    Reaction,
    thaw_json,
    to_jsonable,
)
from agentic_rv.projection import FieldProjection, identity_abstraction
from agentic_rv.protocols import Abstraction, Monitor, Projection, VerdictNormalizer


def strict_common_normalizer(value: JSONValue) -> CommonVerdict:
    """Accept only an explicit common verdict (or its exact wire value)."""

    if isinstance(value, CommonVerdict):
        return value
    if isinstance(value, str):
        try:
            return CommonVerdict(value)
        except ValueError as exc:
            raise ValueError(f"no normalization configured for native verdict {value!r}") from exc
    raise ValueError(f"no normalization configured for native verdict {value!r}")


@dataclass(frozen=True, slots=True)
class MappingNormalizer:
    """Map arbitrary native verdicts to the common verdict domain."""

    mappings: tuple[tuple[JSONValue, CommonVerdict], ...]

    @classmethod
    def from_mapping(cls, mapping: Mapping[Any, CommonVerdict | str]) -> MappingNormalizer:
        return cls(
            tuple(
                (
                    to_jsonable(native),
                    verdict if isinstance(verdict, CommonVerdict) else CommonVerdict(verdict),
                )
                for native, verdict in mapping.items()
            )
        )

    def __call__(self, value: JSONValue) -> CommonVerdict:
        comparable = thaw_json(value)
        for native, verdict in self.mappings:
            if thaw_json(native) == comparable:
                return verdict
        raise ValueError(f"native verdict has no configured mapping: {value!r}")


@dataclass(frozen=True, slots=True)
class ThresholdNormalizer:
    """Normalize a numeric risk score with configurable boundaries."""

    reject_at: float
    inconclusive_at: float

    def __post_init__(self) -> None:
        if self.inconclusive_at > self.reject_at:
            raise ValueError("inconclusive_at must not exceed reject_at")

    def __call__(self, value: JSONValue) -> CommonVerdict:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"expected numeric verdict, got {value!r}")
        if value >= self.reject_at:
            return CommonVerdict.REJECT
        if value >= self.inconclusive_at:
            return CommonVerdict.INCONCLUSIVE
        return CommonVerdict.PERMIT


@dataclass(frozen=True, slots=True)
class MonitorRegistration:
    """Capability description and observation function for one oracle."""

    monitor_id: str
    monitor: Monitor | Callable[[MonitorRequest], Any]
    subscriptions: tuple[str, ...]
    projection: Projection = field(
        default_factory=lambda: FieldProjection(
            include=(
                "event_id",
                "sequence",
                "kind",
                "phase",
                "classification",
                "scope.trace_id",
                "scope.run_id",
            )
        )
    )
    abstraction: Abstraction = identity_abstraction
    normalizer: VerdictNormalizer = strict_common_normalizer
    mode: MonitorMode = MonitorMode.SYNCHRONOUS
    mandatory: bool = True
    deadline_ms: int | None = None
    priority: int = 0
    allowed_reactions: frozenset[Reaction] = field(default_factory=lambda: frozenset(Reaction))
    input_domain: str = "structured"
    queue_size: int = 0

    def __post_init__(self) -> None:
        if not self.monitor_id.strip():
            raise ValueError("monitor_id must not be empty")
        if not callable(self.monitor) and not callable(getattr(self.monitor, "evaluate", None)):
            raise TypeError(f"monitor {self.monitor_id!r} is not callable")
        if not isinstance(self.mode, MonitorMode):
            raise TypeError("monitor mode must be MonitorMode")
        if not all(isinstance(item, Reaction) for item in self.allowed_reactions):
            raise TypeError("allowed_reactions must contain Reaction values")
        if not all(callable(item) for item in (self.projection, self.abstraction, self.normalizer)):
            raise TypeError("projection, abstraction, and normalizer must be callable")
        object.__setattr__(self, "subscriptions", tuple(self.subscriptions))
        if not self.subscriptions:
            raise ValueError(f"monitor {self.monitor_id!r} requires at least one subscription")
        if any(not item.strip() for item in self.subscriptions):
            raise ValueError("monitor subscriptions must not be empty")
        if self.deadline_ms is not None and self.deadline_ms <= 0:
            raise ValueError("monitor deadline_ms must be positive")
        if self.queue_size < 0:
            raise ValueError("monitor queue_size must be non-negative (zero means unbounded)")

    def matches(self, kind: str) -> bool:
        return any(fnmatch.fnmatchcase(kind, pattern) for pattern in self.subscriptions)


@dataclass(slots=True)
class CallableMonitor:
    """Adapt a plain sync or async callable to the monitor protocol."""

    function: Callable[[MonitorRequest], Any]

    def evaluate(self, request: MonitorRequest) -> Any:
        return self.function(request)


@dataclass(slots=True)
class HTTPMonitor:
    """Versioned JSON-over-HTTP monitor client implemented with the standard library."""

    url: str
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    timeout_seconds: float = 5.0
    retries: int = 0
    retry_backoff_seconds: float = 0.1
    verify_tls: bool = True
    allow_insecure_http: bool = False
    max_response_bytes: int = 1_048_576

    def __post_init__(self) -> None:
        if not self.url.startswith(("http://", "https://")):
            raise ValueError("HTTP monitor URL must use http:// or https://")
        if self.url.startswith("http://") and not self.allow_insecure_http:
            raise ValueError("plain HTTP requires allow_insecure_http=True")
        if self.timeout_seconds <= 0 or self.retries < 0 or self.retry_backoff_seconds < 0:
            raise ValueError("invalid HTTP monitor timeout/retry settings")
        if self.max_response_bytes < 1:
            raise ValueError("max_response_bytes must be positive")
        object.__setattr__(self, "headers", dict(self.headers))

    async def evaluate(self, request: MonitorRequest) -> MonitorResult | None:
        timeout = self.timeout_seconds
        if request.deadline_at is not None:
            remaining = (request.deadline_at.astimezone(UTC) - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                raise TimeoutError("monitor request deadline already expired")
            timeout = min(timeout, remaining)
        response = await asyncio.to_thread(self._post, request.to_dict(), timeout)
        if response is None:
            return None
        verdict = response.get("verdict")
        if "verdict" not in response:
            return None
        diagnostics = response.get("diagnostics", {})
        if not isinstance(diagnostics, Mapping):
            raise ProtocolError("HTTP monitor diagnostics must be an object")
        final = response.get("final")
        if final is not None and not isinstance(final, bool):
            raise ProtocolError("HTTP monitor final must be boolean or null")
        return MonitorResult(
            verdict=to_jsonable(verdict),
            diagnostics={str(key): to_jsonable(value) for key, value in diagnostics.items()},
            replacement=to_jsonable(response.get("replacement")),
            final=final,
        )

    def _post(
        self,
        payload: Mapping[str, JSONValue],
        timeout_seconds: float,
    ) -> Mapping[str, Any] | None:
        body = json.dumps(thaw_json(payload), ensure_ascii=False).encode("utf-8")
        headers = {"content-type": "application/json", "accept": "application/json", **self.headers}
        context = None if self.verify_tls else ssl._create_unverified_context()
        handlers: list[Any] = [_NoRedirectHandler()]
        if self.url.startswith("https://"):
            handlers.append(urllib.request.HTTPSHandler(context=context))
        opener = urllib.request.build_opener(*handlers)
        last_error: BaseException | None = None
        deadline = time_monotonic() + timeout_seconds
        for attempt in range(self.retries + 1):
            try:
                remaining = deadline - time_monotonic()
                if remaining <= 0:
                    raise TimeoutError("HTTP monitor deadline expired")
                request = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
                with opener.open(request, timeout=remaining) as response:
                    content_type = response.headers.get_content_type()
                    if content_type != "application/json":
                        raise ProtocolError(
                            f"HTTP monitor returned content type {content_type!r}, expected application/json"
                        )
                    raw = response.read(self.max_response_bytes + 1)
                    if len(raw) > self.max_response_bytes:
                        raise ProtocolError("HTTP monitor response exceeds configured byte limit")
                    parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, Mapping):
                    raise ProtocolError("HTTP monitor response must be a JSON object")
                self._validate_envelope(parsed, payload)
                return parsed
            except (OSError, TimeoutError, urllib.error.URLError, json.JSONDecodeError) as exc:
                last_error = exc
                if attempt < self.retries:
                    import time

                    backoff = min(
                        self.retry_backoff_seconds * (2**attempt),
                        max(0.0, deadline - time_monotonic()),
                    )
                    if backoff > 0:
                        time.sleep(backoff)
        assert last_error is not None
        raise last_error

    @staticmethod
    def _validate_envelope(response: Mapping[str, Any], request: Mapping[str, JSONValue]) -> None:
        allowed_fields = {
            "schema_version",
            "monitor_id",
            "event_id",
            "verdict",
            "diagnostics",
            "replacement",
            "final",
        }
        unknown_fields = sorted(set(response) - allowed_fields)
        if unknown_fields:
            joined = ", ".join(repr(field) for field in unknown_fields)
            raise ProtocolError(f"HTTP monitor response has unsupported field(s): {joined}")

        required_fields = {"schema_version", "monitor_id", "event_id"}
        missing_fields = sorted(required_fields - set(response))
        if missing_fields:
            joined = ", ".join(repr(field) for field in missing_fields)
            raise ProtocolError(f"HTTP monitor response is missing required field(s): {joined}")

        if response.get("schema_version") != MONITOR_RESULT_SCHEMA:
            raise ProtocolError(
                f"HTTP monitor returned unsupported schema {response.get('schema_version')!r}"
            )
        for field_name in ("event_id", "monitor_id"):
            if response.get(field_name) != request.get(field_name):
                raise ProtocolError(f"HTTP monitor response has mismatched {field_name}")

        if "verdict" not in response:
            result_only_fields = sorted({"diagnostics", "replacement", "final"} & set(response))
            if result_only_fields:
                joined = ", ".join(repr(field) for field in result_only_fields)
                raise ProtocolError(
                    "HTTP monitor no-verdict response cannot contain result field(s): " + joined
                )
            return

        diagnostics = response.get("diagnostics", {})
        if not isinstance(diagnostics, Mapping):
            raise ProtocolError("HTTP monitor diagnostics must be an object")
        final = response.get("final")
        if final is not None and not isinstance(final, bool):
            raise ProtocolError("HTTP monitor final must be boolean or null")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: Any, **__: Any) -> None:
        return None


def time_monotonic() -> float:
    import time

    return time.monotonic()


def coerce_monitor_result(value: Any) -> MonitorResult | None:
    """Coerce a convenient plain native verdict without conflating ``None`` with permit."""

    if value is None:
        return None
    if isinstance(value, MonitorResult):
        return value
    return MonitorResult(verdict=to_jsonable(value))
