from __future__ import annotations

import importlib
import json
import re
from collections.abc import Callable
from typing import Any

import pytest

from agentic_rv.config import (
    DEPLOYMENT_SCHEMA,
    CustomAdapterSpec,
    EnvironmentValue,
)
from agentic_rv.deployment import Deployment
from agentic_rv.errors import ConfigurationError
from agentic_rv.loading import loads_spec
from agentic_rv.models import Reaction


def test_custom_adapter_defaults_and_serialization_are_canonical() -> None:
    default_spec = loads_spec(
        json.dumps({"schema_version": DEPLOYMENT_SCHEMA}),
        format="json",
    )
    assert default_spec.to_dict()["adapters"]["custom"] == []

    spec = loads_spec(
        json.dumps(
            _deployment(
                {
                    "id": "research-agent",
                    "factory": "research.adapters:create",
                    "kwargs": {
                        "token": {
                            "$env": "ADAPTER_TOKEN",
                            "prefix": "Bearer ",
                        },
                        "options": {"retries": 2, "labels": ["one", "two"]},
                    },
                }
            )
        ),
        format="json",
    )

    adapter = spec.adapters.custom[0]
    assert adapter.adapter_id == "research-agent"
    assert adapter.factory == "research.adapters:create"
    assert adapter.enabled is True
    assert adapter.kwargs["token"] == EnvironmentValue(
        "ADAPTER_TOKEN",
        prefix="Bearer ",
    )
    assert adapter.kwargs["options"] == {
        "retries": 2,
        "labels": ("one", "two"),
    }
    assert spec.to_dict()["adapters"]["custom"] == [
        {
            "id": "research-agent",
            "factory": "research.adapters:create",
            "kwargs": {
                "token": {
                    "$env": "ADAPTER_TOKEN",
                    "prefix": "Bearer ",
                },
                "options": {"retries": 2, "labels": ["one", "two"]},
            },
            "enabled": True,
        }
    ]


def test_valid_custom_factory_is_preflighted_without_invocation(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
calls = 0

class Adapter:
    adapter_id = "external-source"
    adapter_type = "external"

    def __init__(self, runtime):
        self.runtime = runtime

    def capabilities(self, event):
        return frozenset()

def create(*, runtime, label, retries=1):
    global calls
    calls += 1
    return Adapter(runtime)
"""
    )
    deployment = Deployment.from_spec(
        _deployment(
            {
                "id": "external",
                "factory": f"{module_name}:create",
                "kwargs": {"label": "worker", "retries": 3},
            }
        )
    )

    report = deployment.validate()

    module = importlib.import_module(module_name)
    assert module.calls == 0
    assert report.enabled_adapters == ("external",)
    assert report.resolved_imports == (f"{module_name}:create",)
    assert deployment._runtime is None
    assert deployment._adapters == {}


def test_custom_adapter_environment_is_resolved_only_at_trusted_boundaries(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
calls = 0

class Adapter:
    adapter_id = "secured-source"
    adapter_type = "secured"

    def __init__(self, runtime, token, options):
        self.runtime = runtime
        self.token = token
        self.options = options

    def capabilities(self, event):
        return frozenset()

def create(*, runtime, token, options):
    global calls
    calls += 1
    return Adapter(runtime, token, options)
"""
    )
    environment = {
        "ADAPTER_TOKEN": "original-secret",
        "ADAPTER_REGION": "eu-west",
    }
    deployment = Deployment.from_spec(
        _deployment(
            {
                "id": "secured",
                "factory": f"{module_name}:create",
                "kwargs": {
                    "token": {
                        "$env": "ADAPTER_TOKEN",
                        "prefix": "Bearer <",
                        "suffix": ">",
                    },
                    "options": {
                        "regions": [{"$env": "ADAPTER_REGION"}],
                    },
                },
            }
        ),
        environ=environment,
    )
    serialized = deployment.spec.to_dict()
    environment["ADAPTER_TOKEN"] = "changed-secret"
    environment["ADAPTER_REGION"] = "changed-region"

    report = deployment.validate()
    module = importlib.import_module(module_name)
    assert module.calls == 0
    assert "original-secret" not in repr(serialized)
    assert serialized["adapters"]["custom"][0]["kwargs"]["token"] == {
        "$env": "ADAPTER_TOKEN",
        "prefix": "Bearer <",
        "suffix": ">",
    }

    adapter = deployment.get_adapter("secured")
    assert adapter is deployment.get_adapter("secured")
    assert adapter.runtime is deployment.runtime
    assert adapter.token == "Bearer <original-secret>"
    assert adapter.options == {"regions": ["eu-west"]}
    assert module.calls == 1
    assert report.enabled_adapters == ("secured",)

    exposed = deployment.adapters
    assert exposed == {"secured": adapter}
    with pytest.raises(TypeError):
        exposed["other"] = object()  # type: ignore[index]
    deployment.close()


def test_adapters_property_materializes_each_enabled_custom_adapter_once(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
calls = []

class Adapter:
    adapter_type = "test"

    def __init__(self, runtime, name):
        self.runtime = runtime
        self.adapter_id = name
        self.name = name

    def capabilities(self, event):
        return frozenset()

def create(*, runtime, name):
    calls.append(name)
    return Adapter(runtime, name)
"""
    )
    deployment = Deployment.from_spec(
        _deployment(
            {
                "id": "first",
                "factory": f"{module_name}:create",
                "kwargs": {"name": "one"},
            },
            {
                "id": "disabled",
                "factory": "not-an-import-target",
                "enabled": False,
            },
            {
                "id": "second",
                "factory": f"{module_name}:create",
                "kwargs": {"name": "two"},
            },
        )
    )

    assert deployment.enabled_adapters == ("first", "second")
    assert deployment._runtime is None
    assert deployment._adapters == {}

    adapters = deployment.adapters
    module = importlib.import_module(module_name)
    assert tuple(adapters) == ("first", "second")
    assert [adapters[name].name for name in adapters] == ["one", "two"]
    assert module.calls == ["one", "two"]
    assert deployment.get_adapter("first") is adapters["first"]
    assert deployment.get_adapter("second") is adapters["second"]
    assert module.calls == ["one", "two"]
    deployment.close()


def test_structural_system_adapter_with_distinct_lookup_id_is_accepted(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
from agentic_rv.models import Reaction

class Adapter:
    adapter_id = "canonical-source"
    adapter_type = "domain-agent"

    def __init__(self, runtime):
        self.runtime = runtime

    def capabilities(self, event):
        return frozenset({Reaction.ALLOW})

def create(*, runtime):
    return Adapter(runtime)
"""
    )
    deployment = Deployment.from_spec(
        _deployment(
            {
                "id": "deployment-lookup",
                "factory": f"{module_name}:create",
            }
        )
    )

    adapter = deployment.get_adapter("deployment-lookup")

    assert adapter.runtime is deployment.runtime
    assert adapter.adapter_id == "canonical-source"
    assert adapter.adapter_type == "domain-agent"
    assert adapter.capabilities(object()) == frozenset({Reaction.ALLOW})
    deployment.close()


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        (
            "none",
            "returned NoneType; expected a SystemAdapter instance",
        ),
        (
            "class",
            "returned type; expected a SystemAdapter instance",
        ),
        (
            "missing_runtime",
            "without a readable 'runtime' attribute",
        ),
        (
            "raising_runtime",
            "without a readable 'runtime' attribute",
        ),
        (
            "wrong_runtime",
            "whose runtime is not the injected deployment Runtime",
        ),
        (
            "missing_adapter_id",
            "without a readable 'adapter_id' attribute",
        ),
        (
            "empty_adapter_id",
            "with invalid adapter_id; expected a non-empty string",
        ),
        (
            "invalid_adapter_type",
            "with invalid adapter_type; expected a non-empty string",
        ),
        (
            "missing_capabilities",
            "without a readable 'capabilities' attribute",
        ),
        (
            "noncallable_capabilities",
            "with non-callable capabilities; expected capabilities(event)",
        ),
        (
            "wrong_capabilities_signature",
            "whose capabilities method cannot accept one CanonicalEvent",
        ),
    ],
)
def test_invalid_custom_adapter_results_are_rejected_and_not_cached(
    temp_module: Callable[[str], str],
    case: str,
    expected: str,
) -> None:
    module_name = temp_module(
        """
class Adapter:
    def __init__(self, runtime):
        self.runtime = runtime
        self.adapter_id = "canonical-source"
        self.adapter_type = "candidate"
        self.capabilities = lambda event: frozenset()

class RaisingRuntime:
    adapter_id = "canonical-source"
    adapter_type = "candidate"

    @property
    def runtime(self):
        raise RuntimeError("runtime property failed")

    def capabilities(self, event):
        return frozenset()

def create(*, runtime, case):
    if case == "none":
        return None
    if case == "class":
        return Adapter
    if case == "raising_runtime":
        return RaisingRuntime()
    adapter = Adapter(runtime)
    if case == "missing_runtime":
        del adapter.runtime
    elif case == "wrong_runtime":
        adapter.runtime = object()
    elif case == "missing_adapter_id":
        del adapter.adapter_id
    elif case == "empty_adapter_id":
        adapter.adapter_id = " "
    elif case == "invalid_adapter_type":
        adapter.adapter_type = 42
    elif case == "missing_capabilities":
        del adapter.capabilities
    elif case == "noncallable_capabilities":
        adapter.capabilities = frozenset()
    elif case == "wrong_capabilities_signature":
        adapter.capabilities = lambda: frozenset()
    return adapter
"""
    )
    target = f"{module_name}:create"
    deployment = Deployment.from_spec(
        _deployment(
            {
                "id": "candidate",
                "factory": target,
                "kwargs": {"case": case},
            }
        )
    )

    with pytest.raises(
        ConfigurationError,
        match=rf"adapters\.custom\[0\]\.factory: adapter factory "
        rf"{re.escape(target)!r} .*{re.escape(expected)}",
    ):
        deployment.get_adapter("candidate")

    assert deployment._runtime is not None
    assert deployment._adapters == {}
    deployment.close()


def test_rejected_custom_adapter_is_closed_once_without_masking_validation(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
close_calls = 0

class InvalidAdapter:
    adapter_id = ""
    adapter_type = "candidate"

    def __init__(self, runtime):
        self.runtime = runtime

    def capabilities(self, event):
        return frozenset()

    def close(self):
        global close_calls
        close_calls += 1
        raise RuntimeError("cleanup must not mask validation")

def create(*, runtime):
    return InvalidAdapter(runtime)
"""
    )
    deployment = Deployment.from_spec(
        _deployment(
            {
                "id": "candidate",
                "factory": f"{module_name}:create",
            }
        )
    )

    with pytest.raises(
        ConfigurationError,
        match=r"with invalid adapter_id; expected a non-empty string",
    ):
        deployment.get_adapter("candidate")

    module = importlib.import_module(module_name)
    assert module.close_calls == 1
    assert deployment._adapters == {}
    deployment.close()
    assert module.close_calls == 1


def test_disabled_custom_adapter_is_not_imported_or_materialized() -> None:
    deployment = Deployment.from_spec(
        _deployment(
            {
                "id": "disabled",
                "factory": "not-an-import-target",
                "enabled": False,
            }
        )
    )

    report = deployment.validate()

    assert deployment.enabled_adapters == ()
    assert report.enabled_adapters == ()
    assert report.resolved_imports == ()
    assert dict(deployment.adapters) == {}
    assert deployment._runtime is None
    with pytest.raises(
        ConfigurationError,
        match=r"adapters\.custom\[0\]\.enabled: adapter is disabled",
    ):
        deployment.get_adapter("disabled")


@pytest.mark.parametrize("reserved_id", ["langgraph", "mcp", "a2a"])
def test_custom_adapter_ids_cannot_shadow_builtins(reserved_id: str) -> None:
    with pytest.raises(
        ConfigurationError,
        match=(
            rf"adapters\.custom\[0\]\.id: adapter id "
            rf"{reserved_id!r} is reserved"
        ),
    ):
        Deployment.from_spec(
            _deployment(
                {
                    "id": reserved_id,
                    "factory": "example:create",
                }
            )
        )


def test_duplicate_custom_adapter_ids_report_both_locations() -> None:
    with pytest.raises(ConfigurationError) as caught:
        Deployment.from_spec(
            _deployment(
                {
                    "id": "duplicate",
                    "factory": "example:create_one",
                },
                {
                    "id": "duplicate",
                    "factory": "example:create_two",
                },
            )
        )

    message = str(caught.value)
    assert message.startswith("adapters.custom[1].id: duplicate adapter id 'duplicate'")
    assert "first declared at adapters.custom[0].id" in message


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"adapter_id": None}, "custom adapter id must not be empty"),
        ({"adapter_id": 42}, "custom adapter id must not be empty"),
        ({"adapter_id": " "}, "custom adapter id must not be empty"),
        (
            {"factory": None},
            "custom adapter 'custom' factory must not be empty",
        ),
        (
            {"factory": 42},
            "custom adapter 'custom' factory must not be empty",
        ),
        (
            {"factory": " "},
            "custom adapter 'custom' factory must not be empty",
        ),
        (
            {"kwargs": []},
            "custom adapter 'custom' kwargs must have string keys",
        ),
        (
            {"kwargs": {1: "value"}},
            "custom adapter 'custom' kwargs must have string keys",
        ),
        (
            {"kwargs": {"runtime": "override"}},
            "custom adapter 'custom' kwargs must not override runtime",
        ),
    ],
)
def test_programmatic_custom_adapter_construction_is_defensive(
    overrides: dict[str, Any],
    expected: str,
) -> None:
    values: dict[str, Any] = {
        "adapter_id": "custom",
        "factory": "example:create",
        **overrides,
    }

    with pytest.raises(ConfigurationError, match=re.escape(expected)):
        CustomAdapterSpec(**values)


@pytest.mark.parametrize(
    ("custom", "expected"),
    [
        ({}, r"adapters\.custom: expected an array, got dict"),
        ([42], r"adapters\.custom\[0\]: expected an object, got int"),
        (
            [{"factory": "example:create"}],
            r"adapters\.custom\[0\]\.id: required key is missing",
        ),
        (
            [{"id": "custom"}],
            r"adapters\.custom\[0\]\.factory: required key is missing",
        ),
        (
            [
                {
                    "id": "custom",
                    "factory": "example:create",
                    "unexpected": True,
                }
            ],
            r"adapters\.custom\[0\]\.unexpected: unknown key",
        ),
        (
            [
                {
                    "id": "custom",
                    "factory": "example:create",
                    "enabled": "false",
                }
            ],
            r"adapters\.custom\[0\]\.enabled: expected a boolean, got str",
        ),
    ],
)
def test_invalid_custom_adapter_schema_has_precise_paths(
    custom: Any,
    expected: str,
) -> None:
    with pytest.raises(ConfigurationError, match=expected):
        Deployment.from_spec(
            {
                "schema_version": DEPLOYMENT_SCHEMA,
                "adapters": {"custom": custom},
            }
        )


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (
            [],
            r"adapters\.custom\[0\]\.kwargs: expected an object, got list",
        ),
        (
            {"runtime": "user-controlled"},
            r"adapters\.custom\[0\]\.kwargs\.runtime: reserved; "
            r"the deployment injects runtime",
        ),
        (
            {
                "token": {
                    "$env": "TOKEN",
                    "unexpected": True,
                }
            },
            r"adapters\.custom\[0\]\.kwargs\.token\.unexpected: unknown key",
        ),
        (
            {"threshold": float("inf")},
            r"adapters\.custom\[0\]\.kwargs\.threshold: numbers must be finite",
        ),
        (
            {1: "not-a-string-key"},
            r"adapters\.custom\[0\]\.kwargs: object keys must be strings",
        ),
    ],
)
def test_invalid_custom_adapter_kwargs_have_precise_paths(
    kwargs: Any,
    expected: str,
) -> None:
    with pytest.raises(ConfigurationError, match=expected):
        Deployment.from_spec(
            _deployment(
                {
                    "id": "custom",
                    "factory": "example:create",
                    "kwargs": kwargs,
                }
            )
        )


@pytest.mark.parametrize(
    ("factory", "expected"),
    [
        (
            "not-an-import-target",
            r"invalid import target .* expected 'package\.module:attribute'",
        ),
        (
            "_agentic_rv_missing_custom_adapter:create",
            r"module '_agentic_rv_missing_custom_adapter' is not installed",
        ),
    ],
)
def test_custom_adapter_import_errors_include_factory_path(
    factory: str,
    expected: str,
) -> None:
    deployment = Deployment.from_spec(_deployment({"id": "broken", "factory": factory}))

    with pytest.raises(
        ConfigurationError,
        match=rf"adapters\.custom\[0\]\.factory: .*{expected}",
    ):
        deployment.validate()


def test_custom_adapter_import_must_resolve_to_callable(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module("factory = 42\n")
    target = f"{module_name}:factory"
    deployment = Deployment.from_spec(_deployment({"id": "broken", "factory": target}))

    with pytest.raises(
        ConfigurationError,
        match=(
            rf"adapters\.custom\[0\]\.factory: {re.escape(target)!r} "
            r"resolved to int, not a callable"
        ),
    ):
        deployment.validate()


def test_custom_adapter_signature_is_checked_without_invoking_factory(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
calls = 0

def create(*, runtime, required):
    global calls
    calls += 1
    return object()
"""
    )
    deployment = Deployment.from_spec(
        _deployment(
            {
                "id": "broken",
                "factory": f"{module_name}:create",
            }
        )
    )

    with pytest.raises(
        ConfigurationError,
        match=(
            r"adapters\.custom\[0\]\.factory: configured arguments do not "
            r"match custom adapter 'broken' constructor signature"
        ),
    ):
        deployment.validate()

    module = importlib.import_module(module_name)
    assert module.calls == 0
    assert deployment._runtime is None
    assert deployment._adapters == {}


@pytest.mark.parametrize(
    ("factory_name", "detail"),
    [
        ("bad_type", "cannot construct enabled adapter: invalid type"),
        ("bad_value", "cannot construct enabled adapter: invalid value"),
    ],
)
def test_custom_adapter_type_and_value_errors_are_wrapped(
    temp_module: Callable[[str], str],
    factory_name: str,
    detail: str,
) -> None:
    module_name = temp_module(
        """
def bad_type(*, runtime):
    raise TypeError("invalid type")

def bad_value(*, runtime):
    raise ValueError("invalid value")
"""
    )
    deployment = Deployment.from_spec(
        _deployment(
            {
                "id": "broken",
                "factory": f"{module_name}:{factory_name}",
            }
        )
    )

    with pytest.raises(
        ConfigurationError,
        match=rf"adapters\.broken: {detail}",
    ):
        deployment.get_adapter("broken")
    deployment.close()


def test_custom_adapter_runtime_error_identifies_factory(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
def explode(*, runtime):
    raise RuntimeError("constructor exploded")
"""
    )
    target = f"{module_name}:explode"
    deployment = Deployment.from_spec(_deployment({"id": "broken", "factory": target}))

    with pytest.raises(
        ConfigurationError,
        match=(
            rf"adapters\.custom\[0\]\.factory: adapter factory "
            rf"{re.escape(target)!r} raised RuntimeError: constructor exploded"
        ),
    ):
        deployment.get_adapter("broken")
    deployment.close()


def test_custom_adapter_missing_dependency_is_actionable(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
def create(*, runtime):
    raise ModuleNotFoundError(
        "No module named '_missing_adapter_dependency'",
        name="_missing_adapter_dependency",
    )
"""
    )
    deployment = Deployment.from_spec(
        _deployment(
            {
                "id": "broken",
                "factory": f"{module_name}:create",
            }
        )
    )

    with pytest.raises(
        ConfigurationError,
        match=(
            r"adapters\.custom\[0\]\.factory: custom adapter dependency "
            r"'_missing_adapter_dependency' is unavailable"
        ),
    ):
        deployment.get_adapter("broken")
    deployment.close()


def test_custom_adapter_factory_must_be_synchronous(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
async def create(*, runtime):
    return object()
"""
    )
    deployment = Deployment.from_spec(
        _deployment(
            {
                "id": "async",
                "factory": f"{module_name}:create",
            }
        )
    )

    with pytest.raises(
        ConfigurationError,
        match=(
            r"adapters\.custom\[0\]\.factory: "
            r"custom adapter factories must be synchronous"
        ),
    ):
        deployment.get_adapter("async")
    deployment.close()


def _deployment(*custom: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": DEPLOYMENT_SCHEMA,
        "adapters": {"custom": list(custom)},
    }
