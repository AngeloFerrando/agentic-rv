from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from examples.langgraph_http_monitor.server import local_monitor_server

from agentic_rv import MONITOR_REQUEST_SCHEMA, Deployment
from agentic_rv.config import HTTPMonitorSpec

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples" / "langgraph_http_monitor"


def test_local_monitor_server_starts_on_loopback_and_stops_cleanly() -> None:
    with local_monitor_server() as server:
        assert server.url.startswith("http://127.0.0.1:")
        assert server.url.endswith("/monitor")
        assert server.is_running

    assert not server.is_running


def test_deployment_is_valid_and_uses_the_http_monitor() -> None:
    deployment = Deployment.load(EXAMPLE / "deployment.yaml")

    assert deployment.enabled_adapters == ("langgraph",)
    implementation = deployment.spec.monitors[0].implementation
    assert isinstance(implementation, HTTPMonitorSpec)
    assert implementation.allow_insecure_http
    assert deployment.spec.monitors[0].subscriptions == ("langgraph.tool",)

    report = deployment.validate(check_optional_dependencies=False)
    assert report.monitor_ids == ("local-http-policy",)
    assert report.enabled_adapters == ("langgraph",)


def test_real_graph_uses_http_monitor_and_blocks_before_side_effect() -> None:
    pytest.importorskip("langgraph")
    from examples.langgraph_http_monitor import app

    result = app.run_demo()

    assert result.allowed_result == "executed:read_records"
    assert result.blocked_before_effect
    assert result.side_effects == ("read_records",)
    assert result.decision_actions == ("read_records", "delete_records")
    assert result.monitor_requests >= 3
    assert result.runtime_decisions >= 4
    assert result.server_stopped


def test_server_observes_the_versioned_projected_protocol() -> None:
    pytest.importorskip("langgraph")
    from examples.langgraph_http_monitor import app

    with local_monitor_server() as server:
        with app._deployment_for_url(app.CONFIG, server.url) as deployment:
            adapter = deployment.langgraph
            assert adapter is not None
            effects: list[str] = []

            def effect(*, action: str) -> str:
                effects.append(action)
                return action

            adapter.guard_tool(effect, name="effect")(action="read_records")

        requests = server.requests

    decision = next(request for request in requests if request["decision"] is True)
    assert decision["schema_version"] == MONITOR_REQUEST_SCHEMA
    assert decision["monitor_id"] == "local-http-policy"
    assert decision["observation"]["kind"] == "langgraph.tool"
    assert decision["observation"]["payload"] == {
        "tool": "effect",
        "call": {
            "args": [],
            "kwargs": {"action": "read_records"},
        },
    }
    assert effects == ["read_records"]


def test_documented_command_runs_end_to_end() -> None:
    pytest.importorskip("langgraph")
    completed = subprocess.run(
        [sys.executable, "-m", "examples.langgraph_http_monitor.app"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    assert '"allowed_result": "executed:read_records"' in completed.stdout
    assert '"blocked_before_effect": true' in completed.stdout
    assert '"server_stopped": true' in completed.stdout
    assert '"side_effects": [' in completed.stdout
    assert '"read_records"' in completed.stdout
