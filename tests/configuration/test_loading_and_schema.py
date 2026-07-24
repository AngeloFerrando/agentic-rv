from __future__ import annotations

import json
import re
import textwrap
from pathlib import Path

import pytest

from agentic_rv.config import (
    DEFAULT_PROJECTION_INCLUDE,
    DEPLOYMENT_SCHEMA,
    EnvironmentValue,
)
from agentic_rv.errors import ConfigurationError
from agentic_rv.loading import (
    load_spec,
    loads_document,
    loads_spec,
    require_callable,
    resolve_config_value,
    resolve_import,
)


@pytest.mark.parametrize(
    ("suffix", "document"),
    [
        (".json", json.dumps({"schema_version": DEPLOYMENT_SCHEMA})),
        (".yaml", f"schema_version: {DEPLOYMENT_SCHEMA}\n"),
        (".yml", f"schema_version: {DEPLOYMENT_SCHEMA}\n"),
        (".toml", f'schema_version = "{DEPLOYMENT_SCHEMA}"\n'),
    ],
)
def test_load_spec_accepts_all_document_formats(
    tmp_path: Path,
    suffix: str,
    document: str,
) -> None:
    path = tmp_path / f"deployment{suffix}"
    path.write_text(document, encoding="utf-8")

    spec = load_spec(path)

    assert spec.schema_version == DEPLOYMENT_SCHEMA
    assert spec.source_path == str(path.resolve())
    assert spec.monitors == ()
    assert spec.to_dict()["adapters"] == {
        "langgraph": {"enabled": False, "decision_timeout_ms": 1000},
        "mcp": {"enabled": False, "decision_timeout_ms": 1000},
        "a2a": {"enabled": False, "decision_timeout_ms": 1000},
        "custom": [],
    }


@pytest.mark.parametrize(
    ("format_name", "runtime"),
    [
        ("json", '{"trace":{"enabled":"false"}}'),
        ("yaml", 'trace:\n  enabled: "false"'),
        ("toml", 'trace = { enabled = "false" }'),
    ],
)
def test_all_formats_reject_stringly_typed_booleans(
    format_name: str,
    runtime: str,
) -> None:
    if format_name == "json":
        document = '{"schema_version":"' + DEPLOYMENT_SCHEMA + '","runtime":' + runtime + "}"
    elif format_name == "yaml":
        document = f"schema_version: {DEPLOYMENT_SCHEMA}\nruntime:\n{textwrap.indent(runtime, '  ')}"
    else:
        document = f'schema_version = "{DEPLOYMENT_SCHEMA}"\n[runtime]\n{runtime}\n'

    with pytest.raises(
        ConfigurationError,
        match=r"runtime\.trace\.enabled: expected a boolean, got str",
    ):
        loads_spec(document, format=format_name)


@pytest.mark.parametrize(
    ("format_name", "document", "message"),
    [
        (
            "json",
            '{"schema_version":"one","schema_version":"two"}',
            "duplicate JSON object key 'schema_version'",
        ),
        (
            "yaml",
            "schema_version: one\nschema_version: two\n",
            "found duplicate key 'schema_version'",
        ),
        (
            "toml",
            'schema_version = "one"\nschema_version = "two"\n',
            "invalid TOML",
        ),
    ],
)
def test_serializers_reject_duplicate_object_keys(
    format_name: str,
    document: str,
    message: str,
) -> None:
    with pytest.raises(ConfigurationError, match=message):
        loads_document(document, format=format_name, source="duplicate.conf")


@pytest.mark.parametrize(
    ("format_name", "document"),
    [
        ("json", "{"),
        ("yaml", "value: ["),
        ("toml", 'value = "unterminated'),
    ],
)
def test_syntax_errors_include_source_name(
    format_name: str,
    document: str,
) -> None:
    with pytest.raises(ConfigurationError, match=r"broken\.input"):
        loads_document(document, format=format_name, source="broken.input")


@pytest.mark.parametrize(
    ("format_name", "document"),
    [
        ("json", "[]"),
        ("yaml", "[]\n"),
    ],
)
def test_document_root_must_be_an_object(
    format_name: str,
    document: str,
) -> None:
    with pytest.raises(
        ConfigurationError,
        match="document root must be an object, got list",
    ):
        loads_document(document, format=format_name)


def test_unknown_format_and_file_extension_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match=r"unknown format '\.INI'"):
        loads_document("", format=".INI")

    path = tmp_path / "deployment.ini"
    path.write_text("", encoding="utf-8")
    with pytest.raises(
        ConfigurationError,
        match=r"unsupported configuration extension '\.ini'",
    ):
        load_spec(path)


def test_missing_and_non_regular_configuration_paths_are_rejected(
    tmp_path: Path,
) -> None:
    with pytest.raises(ConfigurationError, match="configuration file does not exist"):
        load_spec(tmp_path / "missing.yaml")
    with pytest.raises(ConfigurationError, match="not a regular file"):
        load_spec(tmp_path)


@pytest.mark.parametrize(
    ("patch", "expected_path"),
    [
        ({"unexpected": True}, "unexpected"),
        ({"runtime": {"trace": {"unexpected": True}}}, "runtime.trace.unexpected"),
        (
            {
                "monitors": [
                    {
                        "id": "m",
                        "subscriptions": ["agent.*"],
                        "implementation": {
                            "type": "python",
                            "factory": "example:factory",
                            "unexpected": True,
                        },
                    }
                ]
            },
            "monitors[0].implementation.unexpected",
        ),
        (
            {"adapters": {"mcp": {"unexpected": True}}},
            "adapters.mcp.unexpected",
        ),
    ],
)
def test_unknown_keys_report_their_exact_schema_path(
    patch: dict[str, object],
    expected_path: str,
) -> None:
    deployment: dict[str, object] = {"schema_version": DEPLOYMENT_SCHEMA, **patch}

    with pytest.raises(
        ConfigurationError,
        match=rf"^{re.escape(expected_path)}: unknown key",
    ):
        loads_spec(json.dumps(deployment), format="json")


def test_duplicate_monitor_id_reports_both_locations() -> None:
    monitor = {
        "id": "same",
        "implementation": {"type": "python", "factory": "example:factory"},
        "subscriptions": ["agent.*"],
    }
    deployment = {
        "schema_version": DEPLOYMENT_SCHEMA,
        "monitors": [monitor, dict(monitor)],
    }

    with pytest.raises(ConfigurationError) as caught:
        loads_spec(json.dumps(deployment), format="json")

    assert str(caught.value).startswith("monitors[1].id: duplicate monitor id 'same'")
    assert "first declared at monitors[0].id" in str(caught.value)


@pytest.mark.parametrize(
    ("field", "value", "expected_path"),
    [
        ("subscriptions", ["agent.*", "agent.*"], r"monitors\[0\]\.subscriptions\[1\]"),
        (
            "allowed_reactions",
            ["allow", "allow"],
            r"monitors\[0\]\.allowed_reactions\[1\]",
        ),
    ],
)
def test_duplicate_list_values_report_the_second_item_path(
    field: str,
    value: list[str],
    expected_path: str,
) -> None:
    monitor = {
        "id": "monitor",
        "implementation": {"type": "python", "factory": "example:factory"},
        "subscriptions": ["agent.*"],
        field: value,
    }

    with pytest.raises(ConfigurationError, match=expected_path):
        loads_spec(
            json.dumps(
                {
                    "schema_version": DEPLOYMENT_SCHEMA,
                    "monitors": [monitor],
                }
            ),
            format="json",
        )


def test_duplicate_native_mapping_verdict_reports_entry_path() -> None:
    deployment = _deployment_with_monitor(
        normalizer={
            "type": "mapping",
            "entries": [
                {"native": {"score": 1}, "verdict": "permit"},
                {"native": {"score": 1}, "verdict": "reject"},
            ],
        }
    )

    with pytest.raises(
        ConfigurationError,
        match=r"monitors\[0\]\.normalizer\.entries\[1\]\.native: duplicate native verdict",
    ):
        loads_spec(json.dumps(deployment), format="json")


def test_no_implicit_environment_interpolation() -> None:
    deployment = _deployment_with_monitor(
        implementation={
            "type": "python",
            "factory": "example:factory",
            "kwargs": {
                "token": "${AGENTIC_RV_TOKEN}",
                "nested": ["prefix-${AGENTIC_RV_TOKEN}-suffix"],
            },
        }
    )

    spec = loads_spec(json.dumps(deployment), format="json")
    implementation = spec.monitors[0].implementation

    assert implementation.kwargs["token"] == "${AGENTIC_RV_TOKEN}"  # type: ignore[union-attr]
    assert implementation.kwargs["nested"] == (  # type: ignore[union-attr]
        "prefix-${AGENTIC_RV_TOKEN}-suffix",
    )


def test_explicit_environment_values_resolve_recursively_without_mutating_spec() -> None:
    value = {
        "auth": EnvironmentValue("TOKEN", prefix="Bearer ", suffix="!"),
        "items": (EnvironmentValue("SECOND"), "literal"),
    }

    resolved = resolve_config_value(
        value,
        {"TOKEN": "secret", "SECOND": "two"},
        path="monitors[0].implementation.kwargs",
    )

    assert resolved == {
        "auth": "Bearer secret!",
        "items": ["two", "literal"],
    }
    assert isinstance(value["auth"], EnvironmentValue)


def test_missing_explicit_environment_value_reports_full_path() -> None:
    value = {"nested": (EnvironmentValue("MISSING"),)}

    with pytest.raises(
        ConfigurationError,
        match=(
            r"monitors\[2\]\.implementation\.kwargs\.nested\[0\]: "
            r"environment variable 'MISSING' is not set"
        ),
    ):
        resolve_config_value(
            value,
            {},
            path="monitors[2].implementation.kwargs",
        )


def test_environment_reference_rejects_unknown_keys_at_exact_path() -> None:
    deployment = _deployment_with_monitor(
        implementation={
            "type": "python",
            "factory": "example:factory",
            "kwargs": {
                "auth": {
                    "$env": "TOKEN",
                    "fallback": "must-not-be-accepted",
                }
            },
        }
    )

    with pytest.raises(
        ConfigurationError,
        match=r"monitors\[0\]\.implementation\.kwargs\.auth\.fallback: unknown key",
    ):
        loads_spec(json.dumps(deployment), format="json")


def test_default_projection_is_a_least_privilege_envelope() -> None:
    spec = loads_spec(
        json.dumps(_deployment_with_monitor()),
        format="json",
    )

    projection = spec.monitors[0].projection
    assert projection.include == DEFAULT_PROJECTION_INCLUDE
    assert "payload" not in projection.include
    assert "metadata" not in projection.include
    assert not projection.allow_all


def test_allow_all_projection_requires_an_explicit_empty_include() -> None:
    deployment = _deployment_with_monitor(projection={"allow_all": True, "include": ["payload"]})

    with pytest.raises(
        ConfigurationError,
        match=r"monitors\[0\]\.projection\.include: must be empty",
    ):
        loads_spec(json.dumps(deployment), format="json")

    deployment = _deployment_with_monitor(projection={"allow_all": True})
    spec = loads_spec(json.dumps(deployment), format="json")
    assert spec.monitors[0].projection.allow_all
    assert spec.monitors[0].projection.include == ()


@pytest.mark.parametrize(
    ("target", "message"),
    [
        ("", "non-empty string"),
        ("module", "expected 'package.module:attribute'"),
        ("bad-module:value", "invalid module name"),
        ("json:not_there", "does not define attribute"),
    ],
)
def test_import_resolution_has_actionable_errors(
    target: str,
    message: str,
) -> None:
    with pytest.raises(ConfigurationError, match=message):
        resolve_import(target, path="monitors[0].implementation.factory")


def test_require_callable_rejects_non_callable_target() -> None:
    with pytest.raises(
        ConfigurationError,
        match=r"json:__name__.*resolved to str, not a callable",
    ):
        require_callable(
            "json:__name__",
            path="monitors[0].implementation.factory",
        )


def _deployment_with_monitor(**overrides: object) -> dict[str, object]:
    monitor: dict[str, object] = {
        "id": "monitor",
        "implementation": {
            "type": "python",
            "factory": "example:factory",
        },
        "subscriptions": ["agent.*"],
    }
    monitor.update(overrides)
    return {
        "schema_version": DEPLOYMENT_SCHEMA,
        "monitors": [monitor],
    }
