from __future__ import annotations

import importlib
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from agentic_rv.cli import main
from agentic_rv.config import DEPLOYMENT_SCHEMA
from agentic_rv.models import CanonicalEvent, EventSource
from agentic_rv.trace import JSONLTraceWriter


def test_cli_without_a_command_prints_help_and_succeeds(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main([])

    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""
    assert "usage: agentic-rv" in captured.out
    assert "COMMAND" in captured.out
    assert all(command in captured.out for command in ("validate", "inspect", "replay"))


def test_validate_command_returns_machine_readable_success_without_calling_factory(
    tmp_path: Path,
    temp_module: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    factory_marker = tmp_path / "factory-called"
    module_name = temp_module(
        f"""
from pathlib import Path

calls = 0

def factory(token):
    global calls
    calls += 1
    Path({str(factory_marker)!r}).write_text(token, encoding="utf-8")
    return lambda request: "permit"
"""
    )
    config = _write_config(
        tmp_path,
        _deployment(
            module_name,
            kwargs={"token": {"$env": "CLI_MONITOR_TOKEN"}},
        ),
    )
    monkeypatch.setenv("CLI_MONITOR_TOKEN", "do-not-print-this-secret")

    code = main(["validate", str(config), "--compact"])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == 0
    assert captured.err == ""
    assert payload == {
        "enabled_adapters": [],
        "monitors": ["monitor"],
        "resolved_imports": [f"{module_name}:factory"],
        "schema_version": DEPLOYMENT_SCHEMA,
        "valid": True,
    }
    assert "do-not-print-this-secret" not in captured.out
    assert "do-not-print-this-secret" not in captured.err
    assert not factory_marker.exists()
    assert importlib.import_module(module_name).calls == 0


def test_validate_configuration_error_returns_two_and_no_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = tmp_path / "invalid.json"
    config.write_text(
        json.dumps(
            {
                "schema_version": DEPLOYMENT_SCHEMA,
                "runtime": {"trace": {"enabled": "not-a-boolean"}},
            }
        ),
        encoding="utf-8",
    )

    code = main(["validate", str(config)])

    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.startswith("configuration error: ")
    assert "runtime.trace.enabled" in captured.err


def test_validate_sdk_preflight_can_only_be_skipped_explicitly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _write_config(
        tmp_path,
        {
            "schema_version": DEPLOYMENT_SCHEMA,
            "adapters": {"mcp": {"enabled": True}},
        },
    )
    monkeypatch.setattr(
        "agentic_rv.loading.importlib.util.find_spec",
        lambda name: None,
    )

    checked_code = main(["validate", str(config), "--compact"])
    checked = capsys.readouterr()
    skipped_code = main(["validate", str(config), "--skip-sdk-checks", "--compact"])
    skipped = capsys.readouterr()

    assert checked_code == 2
    assert checked.out == ""
    assert "agentic-rv[mcp]" in checked.err
    assert skipped_code == 0
    assert skipped.err == ""
    assert json.loads(skipped.out)["enabled_adapters"] == ["mcp"]


def test_inspect_expands_defaults_without_importing_or_resolving_secrets(
    tmp_path: Path,
    temp_module: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import_marker = tmp_path / "module-imported"
    factory_marker = tmp_path / "factory-called"
    module_name = temp_module(
        f"""
from pathlib import Path

Path({str(import_marker)!r}).write_text("yes", encoding="utf-8")

def factory(token):
    Path({str(factory_marker)!r}).write_text(token, encoding="utf-8")
    return lambda request: "permit"
"""
    )
    config = _write_config(
        tmp_path,
        _deployment(
            module_name,
            kwargs={
                "token": {
                    "$env": "INSPECT_TOKEN",
                    "prefix": "Bearer ",
                }
            },
        ),
    )
    monkeypatch.setenv("INSPECT_TOKEN", "inspect-secret")

    code = main(["inspect", str(config), "--compact"])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == 0
    assert captured.err == ""
    assert not import_marker.exists()
    assert not factory_marker.exists()
    assert payload["monitors"][0]["implementation"]["kwargs"]["token"] == {
        "$env": "INSPECT_TOKEN",
        "prefix": "Bearer ",
    }
    assert payload["monitors"][0]["projection"]["include"] == [
        "event_id",
        "sequence",
        "kind",
        "phase",
        "classification",
        "scope.trace_id",
        "scope.run_id",
    ]
    assert "inspect-secret" not in captured.out

    resolved_code = main(["inspect", str(config), "--resolve-imports", "--compact"])
    resolved = capsys.readouterr()
    assert resolved_code == 0
    assert resolved.err == ""
    assert import_marker.read_text(encoding="utf-8") == "yes"
    assert not factory_marker.exists()
    assert "inspect-secret" not in resolved.out


def test_replay_is_offline_fresh_reset_and_trace_output_isolated(
    tmp_path: Path,
    temp_module: Callable[[str], str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    module_name = temp_module(
        """
instances = []

class Monitor:
    def __init__(self):
        self.started = 0
        self.reset_count = 0
        self.closed = 0
        self.requests = []
        instances.append(self)

    def start(self):
        self.started += 1

    def reset(self):
        self.reset_count += 1

    def evaluate(self, request):
        self.requests.append(request)
        return "native-ok"

    def close(self):
        self.closed += 1

def factory():
    return Monitor()
"""
    )
    config_data = _deployment(
        module_name,
        normalizer={
            "type": "mapping",
            "mapping": {"native-ok": "permit"},
        },
    )
    config_data["runtime"] = {
        "trace": {
            "enabled": True,
            "path": "configured-live-trace.jsonl",
        }
    }
    config = _write_config(tmp_path, config_data)
    input_trace = _write_trace(tmp_path / "input.jsonl")
    original_trace = input_trace.read_bytes()

    code = main(
        [
            "replay",
            str(config),
            str(input_trace),
            "--summary-only",
            "--compact",
        ]
    )

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == 0
    assert captured.err == ""
    assert payload == {
        "by_monitor": {"monitor": 2},
        "by_status": {"returned": 2},
        "by_verdict": {"permit": 2},
        "events_replayed": 2,
        "mode": "offline",
        "monitor_responses": 2,
        "trace_output": "disabled",
    }
    assert "responses" not in payload
    assert input_trace.read_bytes() == original_trace
    assert not (tmp_path / "configured-live-trace.jsonl").exists()

    module = importlib.import_module(module_name)
    assert len(module.instances) == 1
    monitor = module.instances[0]
    assert monitor.started == 1
    assert monitor.reset_count == 1
    assert monitor.closed == 1
    assert [request.sequence for request in monitor.requests] == [5, 6]
    assert all(request.offline for request in monitor.requests)


def test_replay_full_output_contains_monitor_responses(
    tmp_path: Path,
    temp_module: Callable[[str], str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    module_name = temp_module(
        """
def factory():
    return lambda request: "permit"
"""
    )
    config = _write_config(tmp_path, _deployment(module_name))
    input_trace = _write_trace(tmp_path / "input.jsonl")

    code = main(["replay", str(config), str(input_trace), "--compact"])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == 0
    assert captured.err == ""
    assert len(payload["responses"]) == 2
    assert {response["event_id"] for response in payload["responses"]} == {"event-5", "event-6"}
    assert all(response["monitor_id"] == "monitor" for response in payload["responses"])


def test_replay_runtime_failure_returns_one_and_no_reset_bypasses_hook(
    tmp_path: Path,
    temp_module: Callable[[str], str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    module_name = temp_module(
        """
instances = []

class Monitor:
    def __init__(self):
        self.closed = False
        instances.append(self)

    def reset(self):
        raise RuntimeError("reset failed deliberately")

    def evaluate(self, request):
        return "permit"

    def close(self):
        self.closed = True

def factory():
    return Monitor()
"""
    )
    config = _write_config(tmp_path, _deployment(module_name))
    input_trace = _write_trace(tmp_path / "input.jsonl")

    failing_code = main(["replay", str(config), str(input_trace), "--compact"])
    failing = capsys.readouterr()
    bypass_code = main(
        [
            "replay",
            str(config),
            str(input_trace),
            "--no-reset",
            "--summary-only",
            "--compact",
        ]
    )
    bypass = capsys.readouterr()

    assert failing_code == 1
    assert failing.out == ""
    assert failing.err == "runtime error: RuntimeError: reset failed deliberately\n"
    assert bypass_code == 0
    assert bypass.err == ""
    assert json.loads(bypass.out)["events_replayed"] == 2
    module = importlib.import_module(module_name)
    assert len(module.instances) == 2
    assert all(instance.closed for instance in module.instances)


def test_replay_rejects_non_increasing_trace_with_input_exit_code(
    tmp_path: Path,
    temp_module: Callable[[str], str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    module_name = temp_module(
        """
def factory():
    return lambda request: "permit"
"""
    )
    config = _write_config(tmp_path, _deployment(module_name))
    trace_path = tmp_path / "bad-order.jsonl"
    writer = JSONLTraceWriter(trace_path)
    try:
        writer.write_event(_event(2))
        writer.write_event(_event(1))
    finally:
        writer.close()

    code = main(["replay", str(config), str(trace_path)])

    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err.startswith("input error: ")
    assert "strictly increasing" in captured.err


def _deployment(
    module_name: str,
    *,
    kwargs: dict[str, object] | None = None,
    normalizer: dict[str, object] | None = None,
) -> dict[str, object]:
    monitor: dict[str, object] = {
        "id": "monitor",
        "implementation": {
            "type": "python",
            "factory": f"{module_name}:factory",
            "kwargs": kwargs or {},
        },
        "subscriptions": ["agent.*"],
    }
    if normalizer is not None:
        monitor["normalizer"] = normalizer
    return {
        "schema_version": DEPLOYMENT_SCHEMA,
        "monitors": [monitor],
    }


def _write_config(tmp_path: Path, data: object) -> Path:
    path = tmp_path / "deployment.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _write_trace(path: Path) -> Path:
    writer = JSONLTraceWriter(path)
    try:
        writer.write_event(_event(5))
        writer.write_event(_event(6))
    finally:
        writer.close()
    return path


def _event(sequence: int) -> CanonicalEvent:
    return replace(
        CanonicalEvent.create(
            source=EventSource("test", "trace"),
            kind="agent.step",
            phase="after",
            payload={"sequence": sequence, "secret": "not-projected"},
        ),
        event_id=f"event-{sequence}",
    ).with_sequence(sequence)
