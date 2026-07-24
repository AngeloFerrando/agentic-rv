from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
from examples.langgraph_policy_and_failures.monitor import create_monitor

from agentic_rv import Deployment, MonitorRequest
from agentic_rv.models import FailureMode, MonitorMode

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples" / "langgraph_policy_and_failures"
CONFIGS = {
    "priority": EXAMPLE / "deployment.yaml",
    "fail_closed": EXAMPLE / "fail_closed.yaml",
    "fail_open": EXAMPLE / "fail_open.yaml",
}


def test_example_monitor_supports_sync_failure_and_async_evaluation() -> None:
    request = MonitorRequest(
        monitor_id="example",
        event_id="event-1",
        sequence=1,
        decision=True,
        observation={"classification": "decision"},
    )

    static = create_monitor(verdict="permit")
    assert static.evaluate(request).verdict == "permit"

    broken = create_monitor(verdict="permit", fail=True)
    with pytest.raises(RuntimeError, match="deliberate monitor failure"):
        broken.evaluate(request)

    delayed = create_monitor(verdict="reject", delay_ms=1)
    result = asyncio.run(delayed.evaluate(request))
    assert result.verdict == "reject"


@pytest.mark.parametrize("scenario", sorted(CONFIGS))
def test_deployments_validate_and_express_the_same_participation_model(scenario: str) -> None:
    deployment = Deployment.load(CONFIGS[scenario])
    report = deployment.validate(check_optional_dependencies=False)

    assert report.enabled_adapters == ("langgraph",)
    assert report.monitor_ids == (
        "alpha-mandatory",
        "zeta-mandatory",
        "optional-review",
        "async-auditor",
    )
    registrations = deployment.spec.monitors
    assert [item.mode for item in registrations] == [
        MonitorMode.SYNCHRONOUS,
        MonitorMode.SYNCHRONOUS,
        MonitorMode.SYNCHRONOUS,
        MonitorMode.ASYNCHRONOUS,
    ]
    assert [item.mandatory for item in registrations] == [True, True, False, True]
    assert deployment.spec.runtime.policy.failure_mode is (
        FailureMode.OPEN if scenario == "fail_open" else FailureMode.CLOSED
    )


def test_real_langgraph_scenarios_show_priority_fail_open_closed_and_advisory() -> None:
    pytest.importorskip("langgraph")
    from examples.langgraph_policy_and_failures.app import run_demo

    result = run_demo()
    priority = result["priority"]
    fail_closed = result["fail_closed"]
    fail_open = result["fail_open"]

    assert priority["outcome"] == "executed"
    assert priority["side_effects"] == ["publish_report"]
    assert priority["online_reaction"] == "allow"
    assert priority["online_response_order"] == [
        "alpha-mandatory",
        "zeta-mandatory",
        "optional-review",
    ]
    assert priority["online_verdicts"] == {
        "alpha-mandatory": "permit",
        "zeta-mandatory": "reject",
        "optional-review": "reject",
    }

    assert fail_closed["outcome"] == "blocked"
    assert fail_closed["side_effects"] == []
    assert fail_closed["online_reaction"] == "block"
    assert fail_closed["online_statuses"]["zeta-mandatory"] == "error"
    assert "blocked tool 'publish_report'" in fail_closed["blocked_message"]

    assert fail_open["outcome"] == "executed"
    assert fail_open["side_effects"] == ["publish_report"]
    assert fail_open["online_reaction"] == "allow"
    assert fail_open["online_statuses"]["zeta-mandatory"] == "error"

    for scenario in result.values():
        assert scenario["async_monitor_in_online_decision"] is False
        assert len(scenario["advisories"]) == 1
        advisory = scenario["advisories"][0]
        assert advisory["monitor_ids"] == ["async-auditor"]
        assert advisory["reaction"] == "log"
        assert scenario["stats"]["monitor_responses"] == 4


def test_documented_module_command_runs_end_to_end() -> None:
    pytest.importorskip("langgraph")
    completed = subprocess.run(
        [sys.executable, "-m", "examples.langgraph_policy_and_failures.app"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    assert '"priority": {' in completed.stdout
    assert '"fail_closed": {' in completed.stdout
    assert '"fail_open": {' in completed.stdout
    assert '"async_monitor_in_online_decision": false' in completed.stdout
