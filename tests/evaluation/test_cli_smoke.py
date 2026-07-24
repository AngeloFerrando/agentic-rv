from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from pathlib import Path


def _environment(root: Path) -> dict[str, str]:
    environment = dict(os.environ)
    paths = [str(root), str(root / "src")]
    if environment.get("PYTHONPATH"):
        paths.append(environment["PYTHONPATH"])
    environment["PYTHONPATH"] = os.pathsep.join(paths)
    return environment


def test_public_cli_runs_fresh_workers_and_regenerates_reports(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[2]
    output = tmp_path / "evaluation-output"
    conditions = (
        "direct.callable,langgraph.tool.m0,trace.off,trace.buffered,intervention.allow,intervention.block"
    )
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "evaluation.benchmarks",
            "run",
            "--profile",
            "quick",
            "--output",
            str(output),
            "--seed",
            "1234",
            "--workers",
            "1",
            "--warmup-batches",
            "0",
            "--batches",
            "1",
            "--target-batch-ms",
            "1",
            "--bootstrap-resamples",
            "50",
            "--conditions",
            conditions,
        ],
        cwd=root,
        env=_environment(root),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr

    expected = {
        "raw.csv",
        "summary.csv",
        "metadata.json",
        "table.md",
        "table.tex",
        "report.json",
    }
    assert expected <= {path.name for path in output.iterdir()}
    assert (output / "plots").is_dir()

    metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["status"] == "complete"
    assert metadata["seed"] == 1234
    assert len(metadata["schedule"]) == 6
    assert metadata["completed_workers"] == 6

    with (output / "raw.csv").open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert {row["condition"] for row in rows} == set(conditions.split(","))
    blocked = next(row for row in rows if row["condition"] == "intervention.block")
    assert float(blocked["metric_side_effects"]) == 0
    assert float(blocked["metric_blocked_operations"]) == float(blocked["metric_measured_operations"])
    assert len({row["worker_pid"] for row in rows}) == 6

    before = (output / "summary.csv").read_text(encoding="utf-8")
    report = subprocess.run(
        [
            sys.executable,
            "-m",
            "evaluation.benchmarks",
            "report",
            "--input",
            str(output),
            "--bootstrap-resamples",
            "50",
        ],
        cwd=root,
        env=_environment(root),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert report.returncode == 0, report.stdout + report.stderr
    assert (output / "summary.csv").read_text(encoding="utf-8") == before
