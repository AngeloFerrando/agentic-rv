from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest

from evaluation.benchmarks import HARNESS_SCHEMA
from evaluation.benchmarks.coordinator import run_benchmarks
from evaluation.benchmarks.profiles import BenchmarkProfile


def test_run_benchmarks_writes_partial_results_before_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "evaluation-output"
    profile = BenchmarkProfile(
        name="quick",
        workers=2,
        warmup_batches=0,
        batches=1,
        target_batch_ms=1.0,
        bootstrap_resamples=50,
    )
    calls = 0

    def fake_run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        if "--output" in command:
            output_path = Path(command[command.index("--output") + 1])
        else:
            output_path = None

        payload = {
            "schema": HARNESS_SCHEMA,
            "status": "ok",
            "condition": {"name": "direct.callable", "category": "direct", "baseline": None},
            "worker_id": 0,
            "order_index": 0,
            "loops": 1,
            "rows": [
                {
                    "schema": HARNESS_SCHEMA,
                    "condition": "direct.callable",
                    "category": "direct",
                    "baseline": "",
                    "worker_id": 0,
                    "order_index": 0,
                    "batch_index": 0,
                    "loops": 1,
                    "wall_ns": 1,
                    "cpu_ns": 1,
                    "wall_ns_per_op": 1.0,
                    "cpu_ns_per_op": 1.0,
                    "worker_seed": 1234,
                }
            ],
            "metrics": {},
            "pid": 42,
        }
        if output_path is not None:
            output_path.write_text(json.dumps(payload), encoding="utf-8")
            if calls == 1:
                return subprocess.CompletedProcess(args=command, returncode=0, stdout="", stderr="")
            raise subprocess.TimeoutExpired(cmd=command, timeout=1.0)
        if command[:2] == ["git", "status"] or command[:2] == ["git", "rev-parse"] or command[:2] == ["git", "branch"]:
            return subprocess.CompletedProcess(args=command, returncode=0, stdout="", stderr="")
        if command[:2] == ["sysctl", "-n"]:
            return subprocess.CompletedProcess(args=command, returncode=0, stdout="", stderr="")
        raise subprocess.TimeoutExpired(cmd=command, timeout=1.0)

    monkeypatch.setattr("evaluation.benchmarks.coordinator.subprocess.run", fake_run)
    monkeypatch.setattr(
        "evaluation.benchmarks.coordinator.collect_metadata",
        lambda **_: {
            "schema": HARNESS_SCHEMA,
            "status": "running",
            "seed": 1234,
            "schedule": [],
        },
    )

    with pytest.raises(RuntimeError, match="worker failed"):
        run_benchmarks(
            profile=profile,
            output_directory=output,
            seed=1234,
            selected_names=("direct.callable",),
        )

    assert (output / "raw.csv").exists()
    with (output / "raw.csv").open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 1
    assert rows[0]["condition"] == "direct.callable"

    metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["status"] == "failed"
    assert metadata["completed_workers"] == 1


def test_run_benchmarks_overwrites_existing_artifacts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "evaluation-output"
    output.mkdir(parents=True, exist_ok=True)
    (output / "metadata.json").write_text('{"status": "stale"}', encoding="utf-8")
    (output / "raw.csv").write_text("stale\n", encoding="utf-8")
    (output / "summary.csv").write_text("stale\n", encoding="utf-8")
    (output / "plots").mkdir(parents=True, exist_ok=True)

    profile = BenchmarkProfile(
        name="quick",
        workers=1,
        warmup_batches=0,
        batches=1,
        target_batch_ms=1.0,
        bootstrap_resamples=50,
    )

    def fake_run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if "--output" in command:
            output_path = Path(command[command.index("--output") + 1])
            output_path.write_text(
                json.dumps(
                    {
                        "schema": HARNESS_SCHEMA,
                        "status": "ok",
                        "condition": {"name": "direct.callable", "category": "direct", "baseline": None},
                        "worker_id": 0,
                        "order_index": 0,
                        "loops": 1,
                        "rows": [
                            {
                                "schema": HARNESS_SCHEMA,
                                "condition": "direct.callable",
                                "category": "direct",
                                "baseline": "",
                                "worker_id": 0,
                                "order_index": 0,
                                "batch_index": 0,
                                "loops": 1,
                                "wall_ns": 1,
                                "cpu_ns": 1,
                                "wall_ns_per_op": 1.0,
                                "cpu_ns_per_op": 1.0,
                                "worker_seed": 1234,
                            }
                        ],
                        "metrics": {},
                        "pid": 42,
                    }
                ),
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(args=command, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("evaluation.benchmarks.coordinator.subprocess.run", fake_run)
    monkeypatch.setattr(
        "evaluation.benchmarks.coordinator.collect_metadata",
        lambda **_: {
            "schema": HARNESS_SCHEMA,
            "status": "running",
            "seed": 1234,
            "schedule": [],
        },
    )

    run_benchmarks(
        profile=profile,
        output_directory=output,
        seed=1234,
        selected_names=("direct.callable",),
    )

    assert (output / "metadata.json").exists()
    assert (output / "raw.csv").exists()
    assert (output / "summary.csv").exists() is False
    metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["status"] == "complete"
