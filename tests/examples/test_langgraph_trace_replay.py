from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_rv import Deployment
from agentic_rv.trace import read_events

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples" / "langgraph_trace_replay"


def test_trace_deployment_is_valid_and_enables_only_langgraph() -> None:
    deployment = Deployment.load(EXAMPLE / "deployment.yaml")

    assert deployment.enabled_adapters == ("langgraph",)
    report = deployment.validate(check_optional_dependencies=False)
    assert report.monitor_ids == ("replay-aware",)
    assert report.enabled_adapters == ("langgraph",)
    assert not (EXAMPLE / "trace-output.jsonl").exists()


def test_real_graph_records_and_replays_offline(tmp_path: Path) -> None:
    pytest.importorskip("langgraph")
    from examples.langgraph_trace_replay import app

    result = app.run_demo(tmp_path)
    trace_path = Path(result["trace_path"])

    assert trace_path.parent == tmp_path
    assert trace_path.is_file()
    assert result["graph_result"] == {
        "action": "read_records",
        "result": "executed:read_records",
    }
    assert result["side_effects"] == ["read_records"]
    assert result["events_recorded"] == result["events_replayed"]
    assert result["record_counts"]["event"] == result["events_recorded"]
    assert result["record_counts"]["decision"] >= 2
    assert result["record_counts"]["monitor_response"] >= 2
    assert result["replay_responses"] > 0
    assert result["replay_all_offline"] is True
    assert result["replay_reset_counts"] == [1]

    events = read_events(trace_path)
    assert [event.sequence for event in events] == list(range(1, len(events) + 1))


def test_documented_app_and_cli_replay_commands(tmp_path: Path) -> None:
    pytest.importorskip("langgraph")
    app_run = subprocess.run(
        [
            sys.executable,
            "-m",
            "examples.langgraph_trace_replay.app",
            "--output-dir",
            str(tmp_path),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert app_run.returncode == 0, app_run.stderr
    app_result = json.loads(app_run.stdout)

    replay_run = subprocess.run(
        [
            sys.executable,
            "-m",
            "agentic_rv.cli",
            "replay",
            str(EXAMPLE / "deployment.yaml"),
            app_result["trace_path"],
            "--summary-only",
            "--compact",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert replay_run.returncode == 0, replay_run.stderr
    replay_result = json.loads(replay_run.stdout)
    assert replay_result["mode"] == "offline"
    assert replay_result["trace_output"] == "disabled"
    assert replay_result["events_replayed"] == app_result["events_recorded"]
    assert replay_result["monitor_responses"] == app_result["replay_responses"]
