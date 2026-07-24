from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from evaluation.benchmarks.specs import condition_available, get_condition


@pytest.mark.skipif(
    not condition_available(get_condition("reelay.direct", available_only=False)),
    reason="reviewed external reelay==25.0.0 is not installed",
)
def test_optional_reelay_direct_and_framework_cells(tmp_path: Path) -> None:
    """Exercise Reelay only in isolated benchmark workers, never pytest itself."""

    root = Path(__file__).resolve().parents[2]
    output = tmp_path / "reelay-evaluation"
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(
        (
            str(root),
            str(root / "src"),
            environment.get("PYTHONPATH", ""),
        )
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "evaluation.benchmarks",
            "run",
            "--profile",
            "quick",
            "--output",
            str(output),
            "--workers",
            "1",
            "--warmup-batches",
            "0",
            "--batches",
            "1",
            "--target-batch-ms",
            "1",
            "--bootstrap-resamples",
            "25",
            "--conditions",
            "reelay.direct,reelay.agentic_rv",
        ],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert report["summary_rows"] == 2
