"""Lazy construction of a configured runtime and its built-in adapters."""

from __future__ import annotations

import asyncio
import inspect
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from agentic_rv.config import (
    CommonNormalizerSpec,
    CustomAdapterSpec,
    DeploymentSpec,
    HTTPMonitorSpec,
    MappingNormalizerSpec,
    MonitorSpec,
    ProtocolAdapterSpec,
    PythonMonitorSpec,
    ThresholdNormalizerSpec,
)
from agentic_rv.errors import ConfigurationError
from agentic_rv.loading import (
    check_adapter_dependencies,
    load_spec,
    require_callable,
    resolve_config_value,
)
from agentic_rv.monitors import (
    HTTPMonitor,
    MappingNormalizer,
    MonitorRegistration,
    ThresholdNormalizer,
    strict_common_normalizer,
)
from agentic_rv.policy import DecisionPolicy
from agentic_rv.projection import FieldProjection, identity_abstraction
from agentic_rv.runtime import Runtime
from agentic_rv.trace import AuditWriter, JSONLTraceWriter, NullAuditWriter

_ADAPTER_TARGETS = {
    "langgraph": "agentic_rv.adapters.langgraph:LangGraphAdapter",
    "mcp": "agentic_rv.adapters.mcp:MCPAdapter",
    "a2a": "agentic_rv.adapters.a2a:A2AAdapter",
}


@dataclass(frozen=True, slots=True)
class ValidationReport:
    """A successful, side-effect-free deployment validation result."""

    schema_version: str
    monitor_ids: tuple[str, ...]
    enabled_adapters: tuple[str, ...]
    resolved_imports: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": True,
            "schema_version": self.schema_version,
            "monitors": list(self.monitor_ids),
            "enabled_adapters": list(self.enabled_adapters),
            "resolved_imports": list(self.resolved_imports),
        }


class Deployment:
    """A deployment specification with lazily materialized runtime resources.

    Parsing a deployment has no monitor, adapter, file-output, or SDK side
    effects.  The runtime is created on first access to :attr:`runtime`; each
    enabled adapter is created only when requested (or when :attr:`adapters` is
    materialized).
    """

    def __init__(
        self,
        spec: DeploymentSpec,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        if not isinstance(spec, DeploymentSpec):
            raise TypeError("spec must be a DeploymentSpec")
        self.spec = spec
        self._environ = dict(os.environ if environ is None else environ)
        self._runtime: Runtime | None = None
        self._adapters: dict[str, Any] = {}
        self._imports: dict[str, Any] = {}
        self._lock = threading.RLock()

    @classmethod
    def load(
        cls,
        path: str | Path,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> Deployment:
        """Load a versioned YAML, JSON, or TOML deployment file."""

        return cls(load_spec(path), environ=environ)

    @classmethod
    def from_spec(
        cls,
        spec: DeploymentSpec | Mapping[str, Any],
        *,
        environ: Mapping[str, str] | None = None,
    ) -> Deployment:
        """Create a deployment from typed configuration or a raw mapping."""

        if isinstance(spec, DeploymentSpec):
            parsed = spec
        elif isinstance(spec, Mapping):
            parsed = DeploymentSpec.from_mapping(spec)
        else:
            raise TypeError("spec must be a DeploymentSpec or mapping")
        return cls(parsed, environ=environ)

    @property
    def runtime(self) -> Runtime:
        """Return the single lazily constructed runtime instance."""

        with self._lock:
            if self._runtime is None:
                self._runtime = self._build_runtime()
            return self._runtime

    @property
    def enabled_adapters(self) -> tuple[str, ...]:
        """Names of built-in and custom adapters enabled by the specification."""

        result: list[str] = []
        if self.spec.adapters.langgraph.enabled:
            result.append("langgraph")
        if self.spec.adapters.mcp.enabled:
            result.append("mcp")
        if self.spec.adapters.a2a.enabled:
            result.append("a2a")
        result.extend(adapter.adapter_id for adapter in self.spec.adapters.custom if adapter.enabled)
        return tuple(result)

    @property
    def adapters(self) -> Mapping[str, Any]:
        """Materialize and expose all enabled adapters."""

        for name in self.enabled_adapters:
            self.get_adapter(name)
        with self._lock:
            return MappingProxyType(dict(self._adapters))

    def get_adapter(self, name: str) -> Any:
        """Return one enabled adapter, constructing it on first use."""

        custom = self._custom_adapter_spec(name)
        if name not in _ADAPTER_TARGETS and custom is None:
            expected = ", ".join(
                sorted((*_ADAPTER_TARGETS, *(item.adapter_id for item in self.spec.adapters.custom)))
            )
            raise ConfigurationError(f"adapters.{name}: unknown adapter; expected one of: {expected}")
        if name not in self.enabled_adapters:
            path = (
                f"adapters.custom[{custom[0]}].enabled" if custom is not None else f"adapters.{name}.enabled"
            )
            raise ConfigurationError(f"{path}: adapter is disabled in this deployment")
        with self._lock:
            if name not in self._adapters:
                self._adapters[name] = self._build_adapter(name)
            return self._adapters[name]

    @property
    def langgraph(self) -> Any | None:
        return self.get_adapter("langgraph") if self.spec.adapters.langgraph.enabled else None

    @property
    def mcp(self) -> Any | None:
        return self.get_adapter("mcp") if self.spec.adapters.mcp.enabled else None

    @property
    def a2a(self) -> Any | None:
        return self.get_adapter("a2a") if self.spec.adapters.a2a.enabled else None

    def validate(
        self,
        *,
        check_optional_dependencies: bool = True,
    ) -> ValidationReport:
        """Resolve imports, signatures, environment references, and SDK extras.

        User factories are *not* invoked. Import resolution still executes the
        ordinary top-level code of the referenced Python modules, so deployment
        authors must treat import targets as trusted code.
        """

        resolved: list[str] = []
        for index, monitor in enumerate(self.spec.monitors):
            prefix = f"monitors[{index}]"
            implementation = monitor.implementation
            if isinstance(implementation, PythonMonitorSpec):
                factory_path = f"{prefix}.implementation.factory"
                factory = self._resolve_callable(implementation.factory, path=factory_path)
                self._validate_invocation(
                    factory,
                    dict(implementation.kwargs),
                    path=factory_path,
                    role="monitor factory",
                )
                resolve_config_value(
                    implementation.kwargs,
                    self._environ,
                    path=f"{prefix}.implementation.kwargs",
                )
                resolved.append(implementation.factory)
            else:
                for name, value in implementation.headers.items():
                    if hasattr(value, "resolve"):
                        value.resolve(
                            self._environ,
                            path=f"{prefix}.implementation.headers.{name}",
                        )

            if monitor.abstraction is not None:
                abstraction_path = f"{prefix}.abstraction"
                abstraction = self._resolve_callable(monitor.abstraction, path=abstraction_path)
                self._validate_positional_call(
                    abstraction,
                    1,
                    path=abstraction_path,
                    role="abstraction",
                )
                resolved.append(monitor.abstraction)

        validator_target = self.spec.runtime.policy.replacement_validator
        if validator_target is not None:
            validator = self._resolve_callable(
                validator_target,
                path="runtime.policy.replacement_validator",
            )
            self._validate_positional_call(
                validator,
                2,
                path="runtime.policy.replacement_validator",
                role="replacement validator",
            )
            resolved.append(validator_target)

        advisory_target = self.spec.runtime.advisory_handler
        if advisory_target is not None:
            advisory_handler = self._resolve_callable(
                advisory_target,
                path="runtime.advisory_handler",
            )
            self._validate_positional_call(
                advisory_handler,
                2,
                path="runtime.advisory_handler",
                role="advisory handler",
            )
            resolved.append(advisory_target)

        for name in self._enabled_builtin_adapters():
            if check_optional_dependencies:
                check_adapter_dependencies(name)
            target = _ADAPTER_TARGETS[name]
            adapter_class = self._resolve_callable(target, path=f"adapters.{name}")
            kwargs = self._adapter_kwargs(name)
            self._validate_invocation(
                adapter_class,
                {"runtime": object(), **kwargs},
                path=f"adapters.{name}",
                role=f"{name} adapter constructor",
            )
            resolved.append(target)

        for index, adapter in enumerate(self.spec.adapters.custom):
            if not adapter.enabled:
                continue
            path = f"adapters.custom[{index}]"
            factory = self._resolve_callable(
                adapter.factory,
                path=f"{path}.factory",
            )
            kwargs = resolve_config_value(
                adapter.kwargs,
                self._environ,
                path=f"{path}.kwargs",
            )
            self._validate_invocation(
                factory,
                {"runtime": object(), **kwargs},
                path=f"{path}.factory",
                role=f"custom adapter {adapter.adapter_id!r} constructor",
            )
            resolved.append(adapter.factory)

        return ValidationReport(
            schema_version=self.spec.schema_version,
            monitor_ids=tuple(monitor.monitor_id for monitor in self.spec.monitors),
            enabled_adapters=self.enabled_adapters,
            resolved_imports=tuple(dict.fromkeys(resolved)),
        )

    def close(self) -> None:
        """Close the runtime if it was materialized."""

        with self._lock:
            runtime = self._runtime
        if runtime is not None:
            runtime.close_sync()

    async def aclose(self) -> None:
        """Asynchronous counterpart of :meth:`close`."""

        with self._lock:
            runtime = self._runtime
        if runtime is not None:
            await runtime.close()

    def __enter__(self) -> Deployment:
        self.runtime.start_sync()
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    async def __aenter__(self) -> Deployment:
        await self.runtime.start()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()

    def _build_runtime(self) -> Runtime:
        created_monitors: list[Any] = []
        audit_writer: AuditWriter | None = None
        try:
            registrations = tuple(
                self._build_monitor(
                    index,
                    monitor,
                    created_monitors=created_monitors,
                )
                for index, monitor in enumerate(self.spec.monitors)
            )
            replacement_validator = None
            target = self.spec.runtime.policy.replacement_validator
            if target is not None:
                replacement_validator = self._resolve_callable(
                    target,
                    path="runtime.policy.replacement_validator",
                )
            advisory_handler = None
            advisory_target = self.spec.runtime.advisory_handler
            if advisory_target is not None:
                advisory_handler = self._resolve_callable(
                    advisory_target,
                    path="runtime.advisory_handler",
                )
            policy = DecisionPolicy(
                self.spec.runtime.policy.runtime_config(),
                replacement_validator=replacement_validator,
            )

            trace = self.spec.runtime.trace
            if trace.enabled:
                assert trace.path is not None
                trace_path = self._resolve_output_path(trace.path)
                try:
                    audit_writer = JSONLTraceWriter(
                        trace_path,
                        flush_each_record=trace.flush_each_record,
                    )
                except (OSError, ValueError) as exc:
                    raise ConfigurationError(
                        f"runtime.trace.path: cannot open {str(trace_path)!r}: {exc}"
                    ) from exc
            else:
                audit_writer = NullAuditWriter()
            return Runtime(
                registrations,
                policy=policy,
                audit_writer=audit_writer,
                advisory_handler=advisory_handler,
            )
        except BaseException:
            if audit_writer is not None:
                _close_resources_quietly((audit_writer,))
            _close_resources_quietly(created_monitors)
            raise

    def _build_monitor(
        self,
        index: int,
        monitor_spec: MonitorSpec,
        *,
        created_monitors: list[Any],
    ) -> MonitorRegistration:
        prefix = f"monitors[{index}]"
        implementation = monitor_spec.implementation
        if isinstance(implementation, PythonMonitorSpec):
            path = f"{prefix}.implementation.factory"
            factory = self._resolve_callable(implementation.factory, path=path)
            kwargs = resolve_config_value(
                implementation.kwargs,
                self._environ,
                path=f"{prefix}.implementation.kwargs",
            )
            try:
                monitor = factory(**kwargs)
            except Exception as exc:
                raise ConfigurationError(
                    f"{path}: factory {implementation.factory!r} raised {type(exc).__name__}: {exc}"
                ) from exc
            if inspect.isawaitable(monitor):
                if inspect.iscoroutine(monitor):
                    monitor.close()
                raise ConfigurationError(
                    f"{path}: monitor factories must be synchronous; "
                    "the configured factory returned an awaitable"
                )
            created_monitors.append(monitor)
            evaluate = getattr(monitor, "evaluate", None)
            if not callable(monitor) and not callable(evaluate):
                raise ConfigurationError(
                    f"{path}: factory returned {type(monitor).__name__}; "
                    "expected a callable or an object with evaluate(request)"
                )
        elif isinstance(implementation, HTTPMonitorSpec):
            headers: dict[str, str] = {}
            for name, value in implementation.headers.items():
                if isinstance(value, str):
                    headers[name] = value
                else:
                    headers[name] = value.resolve(
                        self._environ,
                        path=f"{prefix}.implementation.headers.{name}",
                    )
            http_options: dict[str, Any] = {
                "url": implementation.url,
                "headers": headers,
                "timeout_seconds": implementation.timeout_seconds,
                "retries": implementation.retries,
                "retry_backoff_seconds": implementation.retry_backoff_seconds,
                "verify_tls": implementation.verify_tls,
                "allow_insecure_http": implementation.allow_insecure_http,
                "max_response_bytes": implementation.max_response_bytes,
            }
            if "allow_insecure_http" not in inspect.signature(HTTPMonitor).parameters:
                if implementation.allow_insecure_http:
                    raise ConfigurationError(
                        f"{prefix}.implementation.allow_insecure_http: "
                        "this agentic-rv runtime does not support plain HTTP"
                    )
                http_options.pop("allow_insecure_http")
            monitor = HTTPMonitor(**http_options)
            created_monitors.append(monitor)
        else:  # pragma: no cover - closed typed union, defensive for programmatic input
            raise ConfigurationError(
                f"{prefix}.implementation: unsupported typed implementation {type(implementation).__name__}"
            )

        projection = FieldProjection(
            include=monitor_spec.projection.include,
            exclude=monitor_spec.projection.exclude,
            redact=dict(monitor_spec.projection.redact),
            allow_all=monitor_spec.projection.allow_all,
            mask=monitor_spec.projection.mask,
        )
        abstraction = identity_abstraction
        if monitor_spec.abstraction is not None:
            abstraction = self._resolve_callable(
                monitor_spec.abstraction,
                path=f"{prefix}.abstraction",
            )

        normalizer_spec = monitor_spec.normalizer
        if isinstance(normalizer_spec, CommonNormalizerSpec):
            normalizer = strict_common_normalizer
        elif isinstance(normalizer_spec, MappingNormalizerSpec):
            normalizer = MappingNormalizer(normalizer_spec.mapping)
        elif isinstance(normalizer_spec, ThresholdNormalizerSpec):
            normalizer = ThresholdNormalizer(
                reject_at=normalizer_spec.reject_at,
                inconclusive_at=normalizer_spec.inconclusive_at,
            )
        else:  # pragma: no cover - closed typed union, defensive for programmatic input
            raise ConfigurationError(
                f"{prefix}.normalizer: unsupported typed normalizer {type(normalizer_spec).__name__}"
            )

        return MonitorRegistration(
            monitor_id=monitor_spec.monitor_id,
            monitor=monitor,
            subscriptions=monitor_spec.subscriptions,
            projection=projection,
            abstraction=abstraction,
            normalizer=normalizer,
            mode=monitor_spec.mode,
            mandatory=monitor_spec.mandatory,
            deadline_ms=monitor_spec.deadline_ms,
            priority=monitor_spec.priority,
            allowed_reactions=monitor_spec.allowed_reactions,
            input_domain=monitor_spec.input_domain,
            queue_size=monitor_spec.queue_size,
        )

    def _build_adapter(self, name: str) -> Any:
        custom = self._custom_adapter_spec(name)
        if custom is not None:
            index, custom_spec = custom
            target = custom_spec.factory
            path = f"adapters.custom[{index}].factory"
            adapter_class = self._resolve_callable(target, path=path)
            kwargs = resolve_config_value(
                custom_spec.kwargs,
                self._environ,
                path=f"adapters.custom[{index}].kwargs",
            )
        else:
            target = _ADAPTER_TARGETS[name]
            path = f"adapters.{name}"
            adapter_class = self._resolve_callable(target, path=path)
            kwargs = self._adapter_kwargs(name)
        try:
            adapter = adapter_class(runtime=self.runtime, **kwargs)
        except (ImportError, ModuleNotFoundError) as exc:
            missing = getattr(exc, "name", None) or str(exc)
            if custom is None:
                raise ConfigurationError(
                    f"adapters.{name}: optional dependency {missing!r} is unavailable; "
                    f"install with: pip install 'agentic-rv[{name}]'"
                ) from exc
            raise ConfigurationError(f"{path}: custom adapter dependency {missing!r} is unavailable") from exc
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(f"adapters.{name}: cannot construct enabled adapter: {exc}") from exc
        except Exception as exc:
            raise ConfigurationError(
                f"{path}: adapter factory {target!r} raised {type(exc).__name__}: {exc}"
            ) from exc
        if inspect.isawaitable(adapter):
            if inspect.iscoroutine(adapter):
                adapter.close()
            raise ConfigurationError(f"{path}: custom adapter factories must be synchronous")
        if custom is not None:
            try:
                self._validate_custom_adapter_result(
                    adapter,
                    runtime=self.runtime,
                    path=path,
                    target=target,
                )
            except BaseException:
                if adapter is not None and not isinstance(adapter, type):
                    _close_resources_quietly((adapter,))
                raise
        return adapter

    def _adapter_kwargs(self, name: str) -> dict[str, Any]:
        if name == "langgraph":
            langgraph_settings = self.spec.adapters.langgraph
            return {
                "adapter_id": langgraph_settings.adapter_id,
                "decision_timeout_ms": langgraph_settings.decision_timeout_ms,
            }
        protocol_settings: ProtocolAdapterSpec
        if name == "mcp":
            protocol_settings = self.spec.adapters.mcp
        elif name == "a2a":
            protocol_settings = self.spec.adapters.a2a
        else:  # pragma: no cover - caller checks against _ADAPTER_TARGETS
            raise ConfigurationError(f"adapters.{name}: unknown built-in adapter")
        return protocol_settings.constructor_kwargs()

    def _enabled_builtin_adapters(self) -> tuple[str, ...]:
        return tuple(name for name in self.enabled_adapters if name in _ADAPTER_TARGETS)

    def _custom_adapter_spec(
        self,
        name: str,
    ) -> tuple[int, CustomAdapterSpec] | None:
        for index, adapter in enumerate(self.spec.adapters.custom):
            if adapter.adapter_id == name:
                return index, adapter
        return None

    def _resolve_callable(self, target: str, *, path: str) -> Any:
        with self._lock:
            if target not in self._imports:
                self._imports[target] = require_callable(target, path=path)
            return self._imports[target]

    @staticmethod
    def _validate_invocation(
        function: Any,
        kwargs: Mapping[str, Any],
        *,
        path: str,
        role: str,
    ) -> None:
        try:
            signature = inspect.signature(function)
        except (TypeError, ValueError):
            return
        try:
            signature.bind(**kwargs)
        except TypeError as exc:
            raise ConfigurationError(
                f"{path}: configured arguments do not match {role} signature {signature}: {exc}"
            ) from exc

    @staticmethod
    def _validate_positional_call(
        function: Any,
        count: int,
        *,
        path: str,
        role: str,
    ) -> None:
        try:
            signature = inspect.signature(function)
        except (TypeError, ValueError):
            return
        try:
            signature.bind(*([object()] * count))
        except TypeError as exc:
            raise ConfigurationError(
                f"{path}: {role} must accept {count} positional argument(s); "
                f"resolved signature is {signature}: {exc}"
            ) from exc

    @staticmethod
    def _validate_custom_adapter_result(
        adapter: Any,
        *,
        runtime: Runtime,
        path: str,
        target: str,
    ) -> None:
        if adapter is None or isinstance(adapter, type):
            raise ConfigurationError(
                f"{path}: adapter factory {target!r} returned "
                f"{type(adapter).__name__}; expected a SystemAdapter instance"
            )

        values: dict[str, Any] = {}
        for attribute in ("runtime", "adapter_id", "adapter_type", "capabilities"):
            try:
                values[attribute] = getattr(adapter, attribute)
            except Exception as exc:
                raise ConfigurationError(
                    f"{path}: adapter factory {target!r} returned "
                    f"{type(adapter).__name__} without a readable {attribute!r} attribute"
                ) from exc

        if values["runtime"] is not runtime:
            raise ConfigurationError(
                f"{path}: adapter factory {target!r} returned "
                f"{type(adapter).__name__} whose runtime is not the injected "
                "deployment Runtime"
            )
        for attribute in ("adapter_id", "adapter_type"):
            value = values[attribute]
            if not isinstance(value, str) or not value.strip():
                raise ConfigurationError(
                    f"{path}: adapter factory {target!r} returned "
                    f"{type(adapter).__name__} with invalid {attribute}; "
                    "expected a non-empty string"
                )

        capabilities = values["capabilities"]
        if not callable(capabilities):
            raise ConfigurationError(
                f"{path}: adapter factory {target!r} returned "
                f"{type(adapter).__name__} with non-callable capabilities; "
                "expected capabilities(event)"
            )
        try:
            signature = inspect.signature(capabilities)
        except (TypeError, ValueError):
            return
        try:
            signature.bind(object())
        except TypeError as exc:
            raise ConfigurationError(
                f"{path}: adapter factory {target!r} returned "
                f"{type(adapter).__name__} whose capabilities method cannot accept "
                f"one CanonicalEvent; resolved signature is {signature}: {exc}"
            ) from exc

    def _resolve_output_path(self, value: str) -> Path:
        path = Path(value)
        if path.is_absolute():
            return path
        if self.spec.source_path is not None:
            return Path(self.spec.source_path).parent / path
        return Path.cwd() / path


def _close_resources_quietly(resources: Any) -> None:
    """Close partially constructed resources once, preserving the primary error."""

    seen: set[int] = set()
    for resource in reversed(tuple(resources)):
        identity = id(resource)
        if identity in seen:
            continue
        seen.add(identity)
        try:
            close = getattr(resource, "close", None)
        except BaseException:
            continue
        if not callable(close):
            continue
        try:
            result = close()
        except BaseException:
            continue
        if inspect.isawaitable(result):
            _await_cleanup_quietly(result)


def _await_cleanup_quietly(awaitable: Any) -> None:
    """Finish an asynchronous cleanup hook, even from a running event loop."""

    async def wait() -> None:
        await awaitable

    def run() -> None:
        try:
            asyncio.run(wait())
        except BaseException:
            return

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        run()
        return
    thread = threading.Thread(
        target=run,
        name="agentic-rv-construction-cleanup",
        daemon=True,
    )
    thread.start()
    thread.join()


__all__ = ["Deployment", "ValidationReport"]
