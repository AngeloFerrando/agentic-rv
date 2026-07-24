from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from examples.langgraph_quickstart.monitor import create_action_policy_monitor

from agentic_rv import Deployment, MonitorRequest

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples" / "langgraph_quickstart"


def test_monitor_native_protocol_allows_and_rejects() -> None:
    monitor = create_action_policy_monitor(
        blocked_actions=["delete_records"],
    )

    allowed = monitor.evaluate(
        MonitorRequest(
            monitor_id="action-policy",
            event_id="event-1",
            sequence=1,
            decision=True,
            observation={
                "payload": {
                    "call": {
                        "args": [],
                        "kwargs": {"action": "read_records"},
                    }
                }
            },
        )
    )
    rejected = monitor.evaluate(
        MonitorRequest(
            monitor_id="action-policy",
            event_id="event-2",
            sequence=2,
            decision=True,
            observation={
                "payload": {
                    "call": {
                        "args": [],
                        "kwargs": {"action": "delete_records"},
                    }
                }
            },
        )
    )

    assert allowed.verdict == "permit"
    assert allowed.final is False
    assert rejected.verdict == "reject"
    assert rejected.final is True
    assert rejected.diagnostics["requests_seen"] == 2


def test_deployment_is_valid_and_enables_only_langgraph() -> None:
    deployment = Deployment.load(EXAMPLE / "deployment.yaml")

    assert deployment.enabled_adapters == ("langgraph",)
    assert deployment.spec.monitors[0].subscriptions == (
        "langgraph.run",
        "langgraph.tool",
    )
    report = deployment.validate(check_optional_dependencies=False)
    assert report.monitor_ids == ("action-policy",)
    assert report.enabled_adapters == ("langgraph",)


def test_real_compiled_graph_allows_and_blocks_before_side_effect() -> None:
    pytest.importorskip("langgraph")
    from examples.langgraph_quickstart import app

    result = app.run_demo()

    assert result["allowed"] == {
        "action": "read_records",
        "result": "executed:read_records",
    }
    assert "blocked tool 'execute_action'" in result["blocked_message"]
    assert result["side_effects"] == ["read_records"]
    assert result["stats"]["events"] > 0
    assert result["stats"]["decisions"] >= 4


def test_documented_command_runs_end_to_end() -> None:
    pytest.importorskip("langgraph")
    completed = subprocess.run(
        [sys.executable, "-m", "examples.langgraph_quickstart.app"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    assert "ALLOW: read_records -> executed:read_records" in completed.stdout
    assert "BLOCK: delete_records -> blocked before execution" in completed.stdout
    assert 'SIDE EFFECTS: ["read_records"]' in completed.stdout
