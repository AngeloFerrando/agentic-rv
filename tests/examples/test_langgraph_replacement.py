from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from agentic_rv import Deployment

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples" / "langgraph_replacement"


def test_replacement_deployment_is_valid() -> None:
    deployment = Deployment.load(EXAMPLE / "deployment.yaml")

    report = deployment.validate(check_optional_dependencies=False)

    assert report.enabled_adapters == ("langgraph",)
    assert report.monitor_ids == ("transfer-limit",)
    assert deployment.spec.runtime.policy.allow_replacement_proposals
    assert deployment.spec.runtime.policy.replacement_validator is not None


def test_real_graph_executes_only_validated_arguments() -> None:
    pytest.importorskip("langgraph")
    from examples.langgraph_replacement import app

    result = app.run_demo()

    assert result["ordinary"]["receipt"] == "sent:40:to:alice"
    assert result["capped"]["receipt"] == "sent:100:to:bob"
    assert result["executed"] == [
        {"recipient": "alice", "amount": 40},
        {"recipient": "bob", "amount": 100},
    ]


def test_documented_replacement_command_runs() -> None:
    pytest.importorskip("langgraph")
    completed = subprocess.run(
        [sys.executable, "-m", "examples.langgraph_replacement.app"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    assert "ALLOW: sent:40:to:alice" in completed.stdout
    assert "REPLACE: requested 250, executed sent:100:to:bob" in completed.stdout
