from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_rv import Deployment

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples" / "langgraph_monitor_pipeline"


def test_deployment_wires_projection_abstraction_and_only_langgraph() -> None:
    deployment = Deployment.load(EXAMPLE / "deployment.yaml")

    assert deployment.enabled_adapters == ("langgraph",)
    spec = deployment.spec.monitors[0]
    assert spec.subscriptions == ("langgraph.tool",)
    assert dict(spec.projection.redact) == {
        "payload.call.kwargs.actor_email": "hash",
        "payload.call.kwargs.api_token": "mask",
        "payload.call.kwargs.internal_note": "drop",
    }
    assert spec.abstraction == ("examples.langgraph_monitor_pipeline.monitor:to_workflow_symbol")
    report = deployment.validate(check_optional_dependencies=False)
    assert report.monitor_ids == ("workflow-prefix",)


def test_abstraction_has_explicit_epsilon_semantics() -> None:
    from examples.langgraph_monitor_pipeline.monitor import to_workflow_symbol

    base = {
        "classification": "decision",
        "phase": "before",
        "payload": {
            "call": {
                "kwargs": {
                    "action": "read_records",
                    "actor_email": "sha256:abc",
                    "api_token": "[MASKED]",
                }
            }
        },
    }

    assert to_workflow_symbol(base) == {
        "symbol": "tool:read_records",
        "action": "read_records",
        "actor_fingerprint": "sha256:abc",
        "credential": "[MASKED]",
        "internal_note_present": False,
    }
    health = json.loads(json.dumps(base))
    health["payload"]["call"]["kwargs"]["action"] = "health_check"
    assert to_workflow_symbol(health) is None
    complete = json.loads(json.dumps(base))
    complete["classification"] = "observation"
    complete["phase"] = "complete"
    assert to_workflow_symbol(complete) is None


def test_real_graph_enforces_prefix_and_sanitizes_monitor_input() -> None:
    pytest.importorskip("langgraph")
    from examples.langgraph_monitor_pipeline import app

    result = app.run_demo()

    assert "blocked tool 'workflow_action'" in result["blocked_message"]
    assert result["read_result"] == "executed:read_records"
    assert result["export_result"] == "executed:export_records"
    assert result["health_result"] == "executed:health_check"
    assert result["side_effects"] == [
        "read_records",
        "export_records",
        "health_check",
    ]

    before_close = result["monitor_before_close"]
    after_close = result["monitor_after_close"]
    assert before_close["requests_seen"] == 3
    assert before_close["lifecycle"] == {"start": 1, "reset": 1, "close": 0}
    assert after_close["lifecycle"] == {"start": 1, "reset": 1, "close": 1}

    encoded = json.dumps(before_close["observations"], sort_keys=True)
    assert app.ACTOR_EMAIL not in encoded
    assert app.API_TOKEN not in encoded
    assert app.INTERNAL_NOTE not in encoded
    assert "[MASKED]" in encoded
    observations = before_close["observations"]
    assert len(observations) == 3
    assert all(item["actor_fingerprint"].startswith("sha256:") for item in observations)
    assert all(item["internal_note_present"] is False for item in observations)
    assert [item["action"] for item in observations] == [
        "export_records",
        "read_records",
        "export_records",
    ]


def test_documented_command_runs_end_to_end_without_exposing_raw_data() -> None:
    pytest.importorskip("langgraph")
    completed = subprocess.run(
        [sys.executable, "-m", "examples.langgraph_monitor_pipeline.app"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    assert "BLOCK: export_records before read_records" in completed.stdout
    assert "ALLOW: export_records after read_records -> executed:export_records" in (completed.stdout)
    assert "EPSILON: health_check -> executed:health_check without monitor delivery" in (completed.stdout)
    assert "MONITOR REQUESTS: 3" in completed.stdout
    assert '"close": 1, "reset": 1, "start": 1' in completed.stdout
    assert "demo-token-do-not-forward" not in completed.stdout
    assert "researcher@example.org" not in completed.stdout
