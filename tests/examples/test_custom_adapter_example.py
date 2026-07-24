from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from examples.custom_adapter.adapter import DemoAdapter

from agentic_rv import Deployment

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples" / "custom_adapter"


def test_custom_adapter_deployment_enables_only_demo() -> None:
    deployment = Deployment.load(EXAMPLE / "deployment.yaml")

    assert deployment.enabled_adapters == ("demo",)
    report = deployment.validate(check_optional_dependencies=False)
    assert report.monitor_ids == ("action-policy",)
    assert report.enabled_adapters == ("demo",)


def test_custom_adapter_allows_and_blocks() -> None:
    with Deployment.load(EXAMPLE / "deployment.yaml") as deployment:
        adapter = deployment.get_adapter("demo")
        assert isinstance(adapter, DemoAdapter)
        assert deployment.get_adapter("demo") is adapter
        assert adapter.execute("read_database")
        assert not adapter.execute("delete_database")
        deployment.runtime.flush_sync()

        stats = deployment.runtime.stats_sync()
        assert stats["decision_events"] == 2
        assert stats["monitor_errors"] == 0


def test_documented_custom_adapter_command_runs() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "examples.custom_adapter.app"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["enabled_adapters"] == ["demo"]
    assert result["read_database_dispatched"] is True
    assert result["delete_database_dispatched"] is False
