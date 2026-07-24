from __future__ import annotations

import importlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from agentic_rv.config import (
    DEPLOYMENT_SCHEMA,
    CommonNormalizerSpec,
    EnvironmentValue,
    HTTPMonitorSpec,
    MappingNormalizerSpec,
    PythonMonitorSpec,
    ThresholdNormalizerSpec,
)
from agentic_rv.deployment import Deployment
from agentic_rv.errors import ConfigurationError
from agentic_rv.loading import check_adapter_dependencies, loads_spec
from agentic_rv.models import (
    CanonicalEvent,
    CommonVerdict,
    EventSource,
    FailureMode,
    MonitorMode,
    Reaction,
)
from agentic_rv.monitors import HTTPMonitor, MappingNormalizer, ThresholdNormalizer
from agentic_rv.policy import PolicyStrategy


def test_python_monitor_spec_preserves_nested_kwargs_and_explicit_env() -> None:
    spec = loads_spec(
        json.dumps(
            _deployment(
                implementation={
                    "type": "python",
                    "factory": "monitor_package:create",
                    "kwargs": {
                        "count": 3,
                        "enabled": False,
                        "nested": {
                            "token": {
                                "$env": "MONITOR_TOKEN",
                                "prefix": "Bearer ",
                            }
                        },
                        "items": [1, "two", None],
                    },
                }
            )
        ),
        format="json",
    )

    implementation = spec.monitors[0].implementation
    assert isinstance(implementation, PythonMonitorSpec)
    assert implementation.factory == "monitor_package:create"
    assert implementation.kwargs["items"] == (1, "two", None)
    token = implementation.kwargs["nested"]["token"]  # type: ignore[index]
    assert token == EnvironmentValue("MONITOR_TOKEN", prefix="Bearer ")
    assert implementation.to_dict()["kwargs"] == {
        "count": 3,
        "enabled": False,
        "nested": {
            "token": {
                "$env": "MONITOR_TOKEN",
                "prefix": "Bearer ",
            }
        },
        "items": [1, "two", None],
    }


def test_http_monitor_spec_is_strict_and_builds_without_network_access() -> None:
    spec = loads_spec(
        json.dumps(
            _deployment(
                implementation={
                    "type": "http",
                    "url": "https://monitor.invalid/v1/evaluate",
                    "headers": {
                        "x-literal": "${NOT_INTERPOLATED}",
                        "authorization": {
                            "$env": "MONITOR_TOKEN",
                            "prefix": "Bearer ",
                        },
                    },
                    "timeout_seconds": 1.25,
                    "retries": 2,
                    "retry_backoff_seconds": 0.0,
                    "verify_tls": False,
                    "max_response_bytes": 4096,
                }
            )
        ),
        format="json",
    )
    implementation = spec.monitors[0].implementation
    assert isinstance(implementation, HTTPMonitorSpec)
    assert implementation.headers["x-literal"] == "${NOT_INTERPOLATED}"

    deployment = Deployment(spec, environ={"MONITOR_TOKEN": "secret-value"})
    try:
        monitor = deployment.runtime.monitors[0].monitor
        assert isinstance(monitor, HTTPMonitor)
        assert monitor.url == "https://monitor.invalid/v1/evaluate"
        assert monitor.headers == {
            "x-literal": "${NOT_INTERPOLATED}",
            "authorization": "Bearer secret-value",
        }
        assert monitor.retries == 2
        assert monitor.max_response_bytes == 4096
        assert "secret-value" not in repr(monitor)
    finally:
        deployment.close()


@pytest.mark.parametrize(
    ("implementation", "path_fragment"),
    [
        (
            {"type": "http", "url": "http://monitor.invalid/evaluate"},
            r"implementation\.url: plain HTTP requires",
        ),
        (
            {"type": "http", "url": "relative/path"},
            r"implementation\.url: must be an absolute",
        ),
        (
            {
                "type": "http",
                "url": "https://monitor.invalid",
                "timeout_seconds": True,
            },
            r"implementation\.timeout_seconds: expected a number, got bool",
        ),
        (
            {
                "type": "http",
                "url": "https://monitor.invalid",
                "retries": -1,
            },
            r"implementation\.retries: must not be negative",
        ),
        (
            {
                "type": "http",
                "url": "https://monitor.invalid",
                "max_response_bytes": 0,
            },
            r"implementation\.max_response_bytes: must be positive",
        ),
    ],
)
def test_invalid_http_monitor_settings_have_precise_paths(
    implementation: dict[str, object],
    path_fragment: str,
) -> None:
    with pytest.raises(
        ConfigurationError,
        match=rf"monitors\[0\]\.{path_fragment}",
    ):
        loads_spec(
            json.dumps(_deployment(implementation=implementation)),
            format="json",
        )


def test_plain_http_requires_and_preserves_explicit_opt_in() -> None:
    spec = loads_spec(
        json.dumps(
            _deployment(
                implementation={
                    "type": "http",
                    "url": "http://127.0.0.1:9/evaluate",
                    "allow_insecure_http": True,
                }
            )
        ),
        format="json",
    )
    implementation = spec.monitors[0].implementation
    assert isinstance(implementation, HTTPMonitorSpec)
    assert implementation.allow_insecure_http


def test_missing_http_header_secret_fails_preflight_without_network() -> None:
    spec = loads_spec(
        json.dumps(
            _deployment(
                implementation={
                    "type": "http",
                    "url": "https://monitor.invalid/evaluate",
                    "headers": {
                        "authorization": {
                            "$env": "MISSING_TOKEN",
                            "prefix": "Bearer ",
                        }
                    },
                }
            )
        ),
        format="json",
    )

    with pytest.raises(
        ConfigurationError,
        match=(
            r"monitors\[0\]\.implementation\.headers\.authorization: "
            r"environment variable 'MISSING_TOKEN' is not set"
        ),
    ):
        Deployment(spec, environ={}).validate()


def test_mapping_normalizer_supports_structured_and_scalar_native_verdicts(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
def factory():
    return lambda request: "ignored"
"""
    )
    spec = loads_spec(
        json.dumps(
            _deployment(
                implementation={
                    "type": "python",
                    "factory": f"{module_name}:factory",
                },
                normalizer={
                    "type": "mapping",
                    "entries": [
                        {"native": True, "verdict": "permit"},
                        {
                            "native": {"risk": ["high", 9]},
                            "verdict": "reject",
                        },
                    ],
                },
            )
        ),
        format="json",
    )
    configured = spec.monitors[0].normalizer
    assert isinstance(configured, MappingNormalizerSpec)
    assert configured.to_dict()["entries"] == [
        {"native": True, "verdict": "permit"},
        {"native": {"risk": ["high", 9]}, "verdict": "reject"},
    ]

    deployment = Deployment(spec)
    try:
        normalizer = deployment.runtime.monitors[0].normalizer
        assert isinstance(normalizer, MappingNormalizer)
        assert normalizer(True) is CommonVerdict.PERMIT
        assert normalizer({"risk": ("high", 9)}) is CommonVerdict.REJECT
        with pytest.raises(ValueError, match="no configured mapping"):
            normalizer(False)
    finally:
        deployment.close()


def test_mapping_normalizer_shorthand_maps_string_keys() -> None:
    spec = loads_spec(
        json.dumps(
            _deployment(
                normalizer={
                    "type": "mapping",
                    "mapping": {
                        "safe": "permit",
                        "unsafe": "reject",
                    },
                }
            )
        ),
        format="json",
    )
    normalizer = spec.monitors[0].normalizer

    assert isinstance(normalizer, MappingNormalizerSpec)
    assert normalizer.mapping == (
        ("safe", CommonVerdict.PERMIT),
        ("unsafe", CommonVerdict.REJECT),
    )


def test_threshold_normalizer_boundaries_are_preserved(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
def factory():
    return lambda request: 0
"""
    )
    spec = loads_spec(
        json.dumps(
            _deployment(
                implementation={
                    "type": "python",
                    "factory": f"{module_name}:factory",
                },
                normalizer={
                    "type": "threshold",
                    "inconclusive_at": 0.4,
                    "reject_at": 0.8,
                },
            )
        ),
        format="json",
    )
    configured = spec.monitors[0].normalizer
    assert isinstance(configured, ThresholdNormalizerSpec)

    deployment = Deployment(spec)
    try:
        normalizer = deployment.runtime.monitors[0].normalizer
        assert isinstance(normalizer, ThresholdNormalizer)
        assert normalizer(0.39) is CommonVerdict.PERMIT
        assert normalizer(0.4) is CommonVerdict.INCONCLUSIVE
        assert normalizer(0.8) is CommonVerdict.REJECT
        with pytest.raises(ValueError, match="expected numeric verdict"):
            normalizer(True)
    finally:
        deployment.close()


@pytest.mark.parametrize(
    ("normalizer", "expected_path"),
    [
        (
            {
                "type": "mapping",
                "mapping": {},
            },
            r"monitors\[0\]\.normalizer\.mapping: must not be empty",
        ),
        (
            {
                "type": "mapping",
                "mapping": {"ok": "permit"},
                "entries": [{"native": "bad", "verdict": "reject"}],
            },
            r"monitors\[0\]\.normalizer: mapping normalizer requires exactly one",
        ),
        (
            {
                "type": "threshold",
                "inconclusive_at": 0.9,
                "reject_at": 0.8,
            },
            r"monitors\[0\]\.normalizer\.inconclusive_at: must not exceed",
        ),
        (
            {"type": "unknown"},
            r"monitors\[0\]\.normalizer\.type: unknown normalizer type",
        ),
    ],
)
def test_invalid_normalizer_specs_report_precise_paths(
    normalizer: dict[str, object],
    expected_path: str,
) -> None:
    with pytest.raises(ConfigurationError, match=expected_path):
        loads_spec(
            json.dumps(_deployment(normalizer=normalizer)),
            format="json",
        )


def test_common_normalizer_is_the_default() -> None:
    spec = loads_spec(json.dumps(_deployment()), format="json")
    assert isinstance(spec.monitors[0].normalizer, CommonNormalizerSpec)


def test_monitor_and_policy_settings_reach_runtime(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
def factory():
    return lambda request: "permit"
"""
    )
    spec_data = _deployment(
        implementation={
            "type": "python",
            "factory": f"{module_name}:factory",
        },
        mode="asynchronous",
        mandatory=False,
        deadline_ms=75,
        priority=12,
        allowed_reactions=["allow", "log"],
        input_domain="automaton-state",
        queue_size=4,
    )
    spec_data["runtime"] = {
        "policy": {
            "strategy": "priority",
            "failure_mode": "open",
            "reject_reaction": "pause",
            "optional_reject_reaction": "log",
            "observe_reaction": "escalate",
            "permit_reaction": "allow",
            "unsupported_fallback": "request_approval",
            "allow_replacement_proposals": True,
        }
    }
    deployment = Deployment.from_spec(spec_data)
    try:
        registration = deployment.runtime.monitors[0]
        policy = deployment.runtime.policy.config

        assert registration.mode is MonitorMode.ASYNCHRONOUS
        assert not registration.mandatory
        assert registration.deadline_ms == 75
        assert registration.priority == 12
        assert registration.allowed_reactions == {
            Reaction.ALLOW,
            Reaction.LOG,
        }
        assert registration.input_domain == "automaton-state"
        assert registration.queue_size == 4
        assert policy.strategy is PolicyStrategy.PRIORITY
        assert policy.failure_mode is FailureMode.OPEN
        assert policy.reject_reaction is Reaction.PAUSE
        assert policy.observe_reaction is Reaction.ESCALATE
        assert policy.unsupported_fallback is Reaction.REQUEST_APPROVAL
        assert policy.allow_replacement_proposals
    finally:
        deployment.close()


def test_invalid_policy_enum_reports_exact_path() -> None:
    spec = {
        "schema_version": DEPLOYMENT_SCHEMA,
        "runtime": {"policy": {"failure_mode": "maybe"}},
    }

    with pytest.raises(
        ConfigurationError,
        match=r"runtime\.policy\.failure_mode: unknown value 'maybe'",
    ):
        Deployment.from_spec(spec)


def test_replacement_validator_and_abstraction_signatures_are_preflighted(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
def factory():
    return lambda request: "permit"

def bad_abstraction():
    return {}

def bad_validator(event):
    return True
"""
    )
    abstraction_spec = _deployment(
        implementation={
            "type": "python",
            "factory": f"{module_name}:factory",
        },
        abstraction=f"{module_name}:bad_abstraction",
    )
    with pytest.raises(
        ConfigurationError,
        match=r"monitors\[0\]\.abstraction: abstraction must accept 1 positional",
    ):
        Deployment.from_spec(abstraction_spec).validate()

    validator_spec: dict[str, object] = {"schema_version": DEPLOYMENT_SCHEMA}
    validator_spec["runtime"] = {
        "policy": {
            "replacement_validator": f"{module_name}:bad_validator",
        }
    }
    with pytest.raises(
        ConfigurationError,
        match=(
            r"runtime\.policy\.replacement_validator: replacement validator "
            r"must accept 2 positional"
        ),
    ):
        Deployment.from_spec(validator_spec).validate()


def test_factory_signature_is_checked_without_invoking_factory(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
calls = 0

def factory(required, *, flag=False):
    global calls
    calls += 1
    return lambda request: "permit"
"""
    )
    deployment = Deployment.from_spec(
        _deployment(
            implementation={
                "type": "python",
                "factory": f"{module_name}:factory",
                "kwargs": {"flag": True},
            }
        )
    )

    with pytest.raises(
        ConfigurationError,
        match=(
            r"monitors\[0\]\.implementation\.factory: configured arguments "
            r"do not match monitor factory signature"
        ),
    ):
        deployment.validate()

    module = importlib.import_module(module_name)
    assert module.calls == 0


def test_factory_errors_and_invalid_results_are_wrapped_with_config_path(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
def raising():
    raise LookupError("construction failed")

def invalid():
    return object()
"""
    )
    raising = Deployment.from_spec(
        _deployment(
            implementation={
                "type": "python",
                "factory": f"{module_name}:raising",
            }
        )
    )
    with pytest.raises(
        ConfigurationError,
        match=(
            r"monitors\[0\]\.implementation\.factory: factory .* "
            r"raised LookupError: construction failed"
        ),
    ):
        _ = raising.runtime

    invalid = Deployment.from_spec(
        _deployment(
            implementation={
                "type": "python",
                "factory": f"{module_name}:invalid",
            }
        )
    )
    with pytest.raises(
        ConfigurationError,
        match=r"monitors\[0\]\.implementation\.factory: factory returned object",
    ):
        _ = invalid.runtime


def test_deployment_is_lazy_and_validation_does_not_invoke_factories(
    tmp_path: Path,
    temp_module: Callable[[str], str],
) -> None:
    imported_marker = tmp_path / "module-imported"
    factory_marker = tmp_path / "factory-called"
    trace_path = tmp_path / "traces" / "audit.jsonl"
    module_name = temp_module(
        f"""
from pathlib import Path

Path({str(imported_marker)!r}).write_text("imported", encoding="utf-8")
calls = 0

def factory(token):
    global calls
    calls += 1
    Path({str(factory_marker)!r}).write_text(token, encoding="utf-8")
    return lambda request: "permit"
"""
    )
    config_path = tmp_path / "deployment.json"
    config_path.write_text(
        json.dumps(
            {
                **_deployment(
                    implementation={
                        "type": "python",
                        "factory": f"{module_name}:factory",
                        "kwargs": {"token": {"$env": "MONITOR_TOKEN"}},
                    }
                ),
                "runtime": {
                    "trace": {
                        "enabled": True,
                        "path": "traces/audit.jsonl",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    deployment = Deployment.load(
        config_path,
        environ={"MONITOR_TOKEN": "resolved-secret"},
    )
    assert not imported_marker.exists()
    assert not factory_marker.exists()
    assert not trace_path.exists()

    report = deployment.validate()
    assert report.monitor_ids == ("monitor",)
    assert imported_marker.read_text(encoding="utf-8") == "imported"
    assert not factory_marker.exists()
    assert not trace_path.exists()

    runtime = deployment.runtime
    assert deployment.runtime is runtime
    assert factory_marker.read_text(encoding="utf-8") == "resolved-secret"
    assert trace_path.exists()
    module = importlib.import_module(module_name)
    assert module.calls == 1
    deployment.close()


def test_default_projection_prevents_payload_and_metadata_reaching_monitor(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
instances = []

class Monitor:
    def __init__(self):
        self.seen = []
        instances.append(self)

    def evaluate(self, request):
        self.seen.append(request.observation)
        return "permit"

def factory():
    return Monitor()
"""
    )
    deployment = Deployment.from_spec(
        _deployment(
            implementation={
                "type": "python",
                "factory": f"{module_name}:factory",
            }
        )
    )
    event = CanonicalEvent.create(
        source=EventSource("test", "source"),
        kind="agent.step",
        phase="after",
        payload={"public": "visible", "secret": "never-disclose"},
        metadata={"credential": "also-secret"},
    )
    try:
        deployment.runtime.observe_sync(event)
        deployment.runtime.flush_sync()
    finally:
        deployment.close()

    module = importlib.import_module(module_name)
    seen = module.instances[0].seen
    assert len(seen) == 1
    assert seen[0]["kind"] == "agent.step"
    assert "payload" not in seen[0]
    assert "metadata" not in seen[0]
    assert "never-disclose" not in repr(seen)
    assert "also-secret" not in repr(seen)


def test_environment_is_snapshotted_when_deployment_is_created(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
received = []

def factory(token):
    received.append(token)
    return lambda request: "permit"
"""
    )
    environment = {"TOKEN": "original"}
    deployment = Deployment.from_spec(
        _deployment(
            implementation={
                "type": "python",
                "factory": f"{module_name}:factory",
                "kwargs": {"token": {"$env": "TOKEN"}},
            }
        ),
        environ=environment,
    )
    environment["TOKEN"] = "changed"
    try:
        _ = deployment.runtime
    finally:
        deployment.close()

    module = importlib.import_module(module_name)
    assert module.received == ["original"]


def test_adapter_specs_preflight_and_construct_lazily(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checks: list[str] = []
    monkeypatch.setattr(
        "agentic_rv.deployment.check_adapter_dependencies",
        checks.append,
    )
    deployment = Deployment.from_spec(
        {
            "schema_version": DEPLOYMENT_SCHEMA,
            "adapters": {
                "langgraph": {
                    "enabled": True,
                    "adapter_id": "graph",
                    "decision_timeout_ms": 10,
                },
                "mcp": {
                    "enabled": True,
                    "adapter_id": "protocol",
                    "decision_timeout_ms": 20,
                    "mode": "passive",
                },
                "a2a": {
                    "enabled": False,
                },
            },
        }
    )

    assert deployment.enabled_adapters == ("langgraph", "mcp")
    assert deployment.a2a is None
    report = deployment.validate()
    assert checks == ["langgraph", "mcp"]
    assert report.enabled_adapters == ("langgraph", "mcp")
    assert deployment._adapters == {}

    graph = deployment.get_adapter("langgraph")
    assert graph is deployment.get_adapter("langgraph")
    assert graph.adapter_id == "graph"
    protocol = deployment.mcp
    assert protocol is not None
    assert protocol.adapter_id == "protocol"
    assert protocol.mode == "passive"
    with pytest.raises(TypeError):
        deployment.adapters["new"] = object()  # type: ignore[index]
    deployment.close()


def test_adapter_errors_are_actionable() -> None:
    deployment = Deployment.from_spec({"schema_version": DEPLOYMENT_SCHEMA})
    with pytest.raises(
        ConfigurationError,
        match=(
            r"adapters\.custom: unknown adapter; "
            r"expected one of: a2a, langgraph, mcp"
        ),
    ):
        deployment.get_adapter("custom")
    with pytest.raises(
        ConfigurationError,
        match=r"adapters\.mcp\.enabled: adapter is disabled",
    ):
        deployment.get_adapter("mcp")

    with pytest.raises(
        ConfigurationError,
        match=r"adapters\.mcp\.interpose: contradicts mode 'passive'",
    ):
        Deployment.from_spec(
            {
                "schema_version": DEPLOYMENT_SCHEMA,
                "adapters": {
                    "mcp": {
                        "interpose": True,
                        "mode": "passive",
                    }
                },
            }
        )


def test_optional_dependency_preflight_reports_all_missing_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agentic_rv.loading.importlib.util.find_spec",
        lambda name: None,
    )

    with pytest.raises(ConfigurationError) as caught:
        check_adapter_dependencies("langgraph")

    message = str(caught.value)
    assert message.startswith("adapters.langgraph:")
    assert "'langgraph'" in message
    assert "'langchain_core'" in message
    assert "agentic-rv[langgraph]" in message


def test_optional_dependency_checks_can_be_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(_: str) -> None:
        raise AssertionError("optional dependency check was not skipped")

    monkeypatch.setattr(
        "agentic_rv.deployment.check_adapter_dependencies",
        unexpected,
    )
    deployment = Deployment.from_spec(
        {
            "schema_version": DEPLOYMENT_SCHEMA,
            "adapters": {"mcp": {"enabled": True}},
        }
    )

    report = deployment.validate(check_optional_dependencies=False)

    assert report.enabled_adapters == ("mcp",)
    deployment.close()


def test_unknown_optional_dependency_group_is_rejected() -> None:
    with pytest.raises(
        ConfigurationError,
        match=r"adapters\.custom: unknown built-in adapter",
    ):
        check_adapter_dependencies("custom")


def _deployment(**monitor_overrides: Any) -> dict[str, object]:
    monitor: dict[str, object] = {
        "id": "monitor",
        "implementation": {
            "type": "python",
            "factory": "example:factory",
        },
        "subscriptions": ["agent.*"],
    }
    monitor.update(monitor_overrides)
    return {
        "schema_version": DEPLOYMENT_SCHEMA,
        "monitors": [monitor],
    }
