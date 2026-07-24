from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agentic_rv.config import (
    DEPLOYMENT_SCHEMA,
    AdaptersSpec,
    DeploymentSpec,
    EnvironmentValue,
    HTTPMonitorSpec,
    LangGraphAdapterSpec,
    MappingNormalizerSpec,
    MonitorSpec,
    PolicySpec,
    ProjectionSpec,
    ProtocolAdapterSpec,
    PythonMonitorSpec,
    RuntimeSpec,
    ThresholdNormalizerSpec,
    TraceSpec,
)
from agentic_rv.deployment import Deployment
from agentic_rv.errors import ConfigurationError
from agentic_rv.loading import (
    check_adapter_dependencies,
    load_spec,
    loads_spec,
    resolve_import,
)


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        ({}, r"schema_version: required key is missing"),
        (
            {"schema_version": "agentic-rv.deployment/v999"},
            r"schema_version: unsupported value",
        ),
        (
            {"schema_version": DEPLOYMENT_SCHEMA, "runtime": []},
            r"runtime: expected an object, got list",
        ),
        (
            {"schema_version": DEPLOYMENT_SCHEMA, "monitors": {}},
            r"monitors: expected an array, got dict",
        ),
        (
            {
                "schema_version": DEPLOYMENT_SCHEMA,
                "runtime": {"trace": {"enabled": True}},
            },
            r"runtime\.trace\.path: required when tracing is enabled",
        ),
        (
            {
                "schema_version": DEPLOYMENT_SCHEMA,
                "runtime": {"trace": {"path": "trace.jsonl"}},
            },
            r"runtime\.trace\.path: remove the path",
        ),
        (
            {
                "schema_version": DEPLOYMENT_SCHEMA,
                "runtime": {
                    "policy": {"replacement_validator": ""},
                },
            },
            r"runtime\.policy\.replacement_validator: must not be empty",
        ),
    ],
)
def test_top_level_runtime_and_version_invariants(
    document: dict[str, object],
    expected: str,
) -> None:
    with pytest.raises(ConfigurationError, match=expected):
        loads_spec(json.dumps(document), format="json")


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"id": ""}, r"monitors\[0\]\.id: must not be empty"),
        ({"subscriptions": []}, r"monitors\[0\]\.subscriptions: must contain"),
        (
            {"subscriptions": "agent.*"},
            r"monitors\[0\]\.subscriptions: expected an array",
        ),
        (
            {"deadline_ms": True},
            r"monitors\[0\]\.deadline_ms: expected an integer or null, got bool",
        ),
        (
            {"queue_size": -1},
            r"monitors\[0\]\.queue_size: must not be negative",
        ),
        (
            {"mode": "sometimes"},
            r"monitors\[0\]\.mode: unknown value 'sometimes'",
        ),
        (
            {"allowed_reactions": [1]},
            r"monitors\[0\]\.allowed_reactions\[0\]: expected a string, got int",
        ),
        (
            {"projection": {"include": ["payload..secret"]}},
            r"monitors\[0\]\.projection\.include\[0\]: invalid projection path",
        ),
        (
            {"projection": {"include": []}},
            r"monitors\[0\]\.projection\.include: must contain at least one",
        ),
        (
            {
                "projection": {
                    "include": ["payload"],
                    "redact": {"payload.secret": "encrypt"},
                }
            },
            r"monitors\[0\]\.projection\.redact\.payload\.secret: expected one of",
        ),
    ],
)
def test_monitor_validation_paths(
    overrides: dict[str, object],
    expected: str,
) -> None:
    monitor = _raw_monitor()
    monitor.update(overrides)

    with pytest.raises(ConfigurationError, match=expected):
        loads_spec(
            json.dumps(
                {
                    "schema_version": DEPLOYMENT_SCHEMA,
                    "monitors": [monitor],
                }
            ),
            format="json",
        )


@pytest.mark.parametrize(
    ("implementation", "expected"),
    [
        (
            {"type": "custom"},
            r"implementation\.type: unknown implementation type 'custom'",
        ),
        (
            {"type": "python", "factory": ""},
            r"implementation\.factory: must not be empty",
        ),
        (
            {
                "type": "python",
                "factory": "example:factory",
                "kwargs": [],
            },
            r"implementation\.kwargs: expected an object",
        ),
        (
            {
                "type": "python",
                "factory": "example:factory",
                "kwargs": {"token": {"$env": ""}},
            },
            r"implementation\.kwargs\.token\.\$env: must not be empty",
        ),
        (
            {
                "type": "python",
                "factory": "example:factory",
                "kwargs": {"token": {"$env": "TOKEN", "prefix": 1}},
            },
            r"implementation\.kwargs\.token\.prefix: expected a string",
        ),
        (
            {
                "type": "http",
                "url": "https://monitor.invalid",
                "headers": {"": "value"},
            },
            r"implementation\.headers\.: header name must not be empty",
        ),
        (
            {
                "type": "http",
                "url": "https://monitor.invalid",
                "headers": {"authorization": 1},
            },
            r"implementation\.headers\.authorization: expected a string",
        ),
        (
            {
                "type": "http",
                "url": "https://monitor.invalid",
                "retry_backoff_seconds": -0.1,
            },
            r"implementation\.retry_backoff_seconds: must not be negative",
        ),
        (
            {
                "type": "http",
                "url": "https://monitor.invalid",
                "verify_tls": "true",
            },
            r"implementation\.verify_tls: expected a boolean, got str",
        ),
    ],
)
def test_implementation_validation_paths(
    implementation: dict[str, object],
    expected: str,
) -> None:
    with pytest.raises(
        ConfigurationError,
        match=rf"monitors\[0\]\.{expected}",
    ):
        loads_spec(
            json.dumps(
                {
                    "schema_version": DEPLOYMENT_SCHEMA,
                    "monitors": [
                        {
                            "id": "monitor",
                            "implementation": implementation,
                            "subscriptions": ["agent.*"],
                        }
                    ],
                }
            ),
            format="json",
        )


@pytest.mark.parametrize(
    ("adapter", "settings", "expected"),
    [
        (
            "langgraph",
            {"decision_timeout_ms": 0},
            r"adapters\.langgraph\.decision_timeout_ms: must be positive",
        ),
        (
            "mcp",
            {"adapter_id": ""},
            r"adapters\.mcp\.adapter_id: must not be empty",
        ),
        (
            "a2a",
            {"mode": "active"},
            r"adapters\.a2a\.mode: expected 'interposing' or 'passive'",
        ),
        (
            "mcp",
            {"interpose": "true"},
            r"adapters\.mcp\.interpose: expected a boolean or null, got str",
        ),
    ],
)
def test_adapter_validation_paths(
    adapter: str,
    settings: dict[str, object],
    expected: str,
) -> None:
    with pytest.raises(ConfigurationError, match=expected):
        loads_spec(
            json.dumps(
                {
                    "schema_version": DEPLOYMENT_SCHEMA,
                    "adapters": {adapter: settings},
                }
            ),
            format="json",
        )


def test_programmatic_configuration_models_enforce_the_same_invariants() -> None:
    with pytest.raises(ConfigurationError, match="variable name"):
        EnvironmentValue(" ")
    with pytest.raises(ConfigurationError, match="prefix and suffix"):
        EnvironmentValue("TOKEN", prefix=1)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match="must contain a string"):
        EnvironmentValue("TOKEN").resolve({"TOKEN": 1})  # type: ignore[dict-item]

    for trace in (
        lambda: TraceSpec(enabled=True),
        lambda: TraceSpec(path="trace.jsonl"),
        lambda: TraceSpec(enabled=True, path=" "),
    ):
        with pytest.raises(ConfigurationError, match=r"runtime\.trace\.path"):
            trace()

    with pytest.raises(ConfigurationError, match="replacement_validator"):
        PolicySpec(replacement_validator=" ")
    with pytest.raises(ConfigurationError, match="allow_all"):
        ProjectionSpec(include=("payload",), allow_all=True)
    with pytest.raises(ConfigurationError, match="at least one path"):
        ProjectionSpec(include=())
    with pytest.raises(ConfigurationError, match="unknown strategies"):
        ProjectionSpec(include=("payload",), redact=(("payload", "encrypt"),))
    with pytest.raises(ConfigurationError, match="invalid projection path"):
        ProjectionSpec(include=("payload..secret",))
    with pytest.raises(ConfigurationError, match="must not be empty"):
        MappingNormalizerSpec(())
    with pytest.raises(ConfigurationError, match="finite"):
        ThresholdNormalizerSpec(reject_at=float("inf"), inconclusive_at=0.5)
    with pytest.raises(ConfigurationError, match="must not exceed"):
        ThresholdNormalizerSpec(reject_at=0.5, inconclusive_at=0.6)
    with pytest.raises(ConfigurationError, match="factory"):
        PythonMonitorSpec("")
    with pytest.raises(ConfigurationError, match="keys must be strings"):
        PythonMonitorSpec("module:factory", {1: "value"})  # type: ignore[dict-item]


@pytest.mark.parametrize(
    "factory",
    [
        lambda: HTTPMonitorSpec("relative"),
        lambda: HTTPMonitorSpec("http://monitor.invalid"),
        lambda: HTTPMonitorSpec("https://monitor.invalid", timeout_seconds=float("inf")),
        lambda: HTTPMonitorSpec("https://monitor.invalid", retries=-1),
        lambda: HTTPMonitorSpec(
            "https://monitor.invalid",
            retry_backoff_seconds=float("nan"),
        ),
        lambda: HTTPMonitorSpec("https://monitor.invalid", max_response_bytes=0),
    ],
)
def test_programmatic_http_spec_rejects_invalid_values(
    factory: Any,
) -> None:
    with pytest.raises(ConfigurationError):
        factory()


def test_programmatic_monitor_and_adapter_specs_reject_invalid_values() -> None:
    implementation = PythonMonitorSpec("module:factory")
    base = MonitorSpec(
        monitor_id="monitor",
        implementation=implementation,
        subscriptions=("agent.*",),
    )
    invalid_monitors = (
        lambda: replace(base, monitor_id=" "),
        lambda: replace(base, subscriptions=()),
        lambda: replace(base, deadline_ms=0),
        lambda: replace(base, queue_size=-1),
        lambda: replace(base, input_domain=" "),
        lambda: replace(base, abstraction=" "),
    )
    for factory in invalid_monitors:
        with pytest.raises(ConfigurationError):
            factory()


@pytest.mark.parametrize(
    "factory",
    [
        lambda: LangGraphAdapterSpec(adapter_id=" "),
        lambda: LangGraphAdapterSpec(decision_timeout_ms=0),
        lambda: ProtocolAdapterSpec(mode="active"),
        lambda: ProtocolAdapterSpec(interpose=True, mode="passive"),
    ],
)
def test_programmatic_adapter_specs_reject_invalid_values(
    factory: Any,
) -> None:
    with pytest.raises(ConfigurationError):
        factory()


def test_programmatic_deployment_rejects_schema_and_monitor_duplicates() -> None:
    monitor = MonitorSpec(
        monitor_id="monitor",
        implementation=PythonMonitorSpec("module:factory"),
        subscriptions=("agent.*",),
    )
    with pytest.raises(ConfigurationError, match="unsupported value"):
        DeploymentSpec(schema_version="unsupported")
    with pytest.raises(ConfigurationError, match="duplicate monitor ids"):
        DeploymentSpec(monitors=(monitor, monitor))


def test_valid_typed_deployment_can_be_passed_directly() -> None:
    typed = DeploymentSpec(
        runtime=RuntimeSpec(),
        adapters=AdaptersSpec(),
    )
    deployment = Deployment.from_spec(typed)

    assert deployment.spec is typed
    assert deployment.enabled_adapters == ()
    assert deployment.langgraph is None
    assert deployment.mcp is None
    assert deployment.a2a is None
    deployment.close()


def test_deployment_type_errors_are_immediate() -> None:
    with pytest.raises(TypeError, match="spec must be a DeploymentSpec"):
        Deployment("not-a-spec")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="DeploymentSpec or mapping"):
        Deployment.from_spec([])  # type: ignore[arg-type]


def test_import_resolution_distinguishes_missing_modules_and_dependencies(
    temp_module: Any,
) -> None:
    with pytest.raises(ConfigurationError, match="is not installed or importable"):
        resolve_import(
            "_agentic_rv_definitely_missing:factory",
            path="implementation.factory",
        )

    module_name = temp_module("import _agentic_rv_missing_dependency\n")
    with pytest.raises(
        ConfigurationError,
        match=r"requires missing dependency '_agentic_rv_missing_dependency'",
    ):
        resolve_import(
            f"{module_name}:factory",
            path="implementation.factory",
        )


def test_optional_dependency_lookup_errors_are_treated_as_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_lookup(_: str) -> None:
        raise ValueError("invalid package metadata")

    monkeypatch.setattr(
        "agentic_rv.loading.importlib.util.find_spec",
        broken_lookup,
    )

    with pytest.raises(ConfigurationError, match="missing module"):
        check_adapter_dependencies("mcp")


def test_load_spec_rejects_non_utf8_input(tmp_path: Path) -> None:
    path = tmp_path / "deployment.json"
    path.write_bytes(b"\xff\xfe")

    with pytest.raises(ConfigurationError, match="cannot read UTF-8"):
        load_spec(path)


def _raw_monitor() -> dict[str, object]:
    return {
        "id": "monitor",
        "implementation": {
            "type": "python",
            "factory": "example:factory",
        },
        "subscriptions": ["agent.*"],
    }
