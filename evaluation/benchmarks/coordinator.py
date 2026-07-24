"""Deterministic fresh-subprocess benchmark coordinator."""

from __future__ import annotations

import csv
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import platform
import random
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from evaluation.benchmarks import HARNESS_SCHEMA
from evaluation.benchmarks.profiles import BenchmarkProfile
from evaluation.benchmarks.specs import (
    Condition,
    all_conditions,
    available_conditions,
    condition_available,
)

_RAW_FIRST_FIELDS = (
    "schema",
    "condition",
    "category",
    "baseline",
    "worker_id",
    "order_index",
    "batch_index",
    "loops",
    "wall_ns",
    "cpu_ns",
    "wall_ns_per_op",
    "cpu_ns_per_op",
    "worker_seed",
    "worker_pid",
)


def run_benchmarks(
    *,
    profile: BenchmarkProfile,
    output_directory: Path,
    seed: int,
    selected_names: tuple[str, ...] = (),
    worker_timeout_seconds: float = 600.0,
) -> Path:
    """Run every selected cell sequentially in a fresh child process."""

    if worker_timeout_seconds <= 0:
        raise ValueError("worker timeout must be positive")
    output_directory = output_directory.resolve()
    output_directory.mkdir(parents=True, exist_ok=True)
    protected = (
        output_directory / "raw.csv",
        output_directory / "metadata.json",
        output_directory / "summary.csv",
    )
    existing = [path for path in protected if path.exists()]
    if existing:
        _reset_output_directory(output_directory)

    conditions = _select_conditions(selected_names)
    jobs = [(condition, worker_id) for condition in conditions for worker_id in range(profile.workers)]
    random.Random(seed).shuffle(jobs)
    schedule = [
        {
            "order_index": index,
            "condition": condition.name,
            "worker_id": worker_id,
            "worker_seed": _worker_seed(seed, condition.name, worker_id),
        }
        for index, (condition, worker_id) in enumerate(jobs)
    ]

    started = time.perf_counter()
    metadata = collect_metadata(
        profile=profile,
        seed=seed,
        conditions=conditions,
        schedule=schedule,
    )
    metadata["status"] = "running"
    _write_json(output_directory / "metadata.json", metadata)

    results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    project_root = Path(__file__).resolve().parents[2]
    for order_index, (condition, worker_id) in enumerate(jobs):
        worker_seed = _worker_seed(seed, condition.name, worker_id)
        specification = {
            "schema": HARNESS_SCHEMA,
            "condition": condition.name,
            "worker_id": worker_id,
            "order_index": order_index,
            "seed": worker_seed,
            "profile": profile.to_dict(),
        }
        with tempfile.TemporaryDirectory(prefix="agentic-rv-eval-worker-") as temporary:
            temp_path = Path(temporary)
            spec_path = temp_path / "spec.json"
            result_path = temp_path / "result.json"
            work_path = temp_path / "work"
            _write_json(spec_path, specification)
            command = [
                sys.executable,
                "-m",
                "evaluation.benchmarks.worker",
                "--spec",
                str(spec_path),
                "--output",
                str(result_path),
                "--work-directory",
                str(work_path),
            ]
            environment = _worker_environment(project_root, worker_seed)
            try:
                completed = subprocess.run(
                    command,
                    cwd=project_root,
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=worker_timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                failure = {
                    **specification,
                    "error_type": "TimeoutExpired",
                    "error": str(exc),
                }
                failures.append(failure)
                break

            if result_path.exists():
                result = json.loads(result_path.read_text(encoding="utf-8"))
            else:
                result = {
                    "schema": HARNESS_SCHEMA,
                    "status": "error",
                    "error_type": "MissingWorkerResult",
                    "error": "worker did not write its result file",
                }
            if completed.returncode != 0 or result.get("status") != "ok":
                failure = {
                    **specification,
                    **result,
                    "returncode": completed.returncode,
                    "stdout": completed.stdout,
                    "stderr": completed.stderr,
                }
                failures.append(failure)
                break
            results.append(result)
            _write_csv(output_directory / "raw.csv", _flatten_rows(results), append=True)
            metadata["completed_workers"] = len(results)
            metadata["raw_batches"] = len(_flatten_rows(results))
            metadata["status"] = "running"
            _write_json(output_directory / "metadata.json", metadata)

    if failures:
        _write_json(output_directory / "failures.json", failures)
        metadata["status"] = "failed"
        metadata["completed_at"] = _now()
        metadata["elapsed_seconds"] = time.perf_counter() - started
        metadata["completed_workers"] = len(results)
        metadata["failed_workers"] = len(failures)
        _write_json(output_directory / "metadata.json", metadata)
        first = failures[0]
        raise RuntimeError(
            f"benchmark worker failed for {first.get('condition')}: "
            f"{first.get('error_type')}: {first.get('error')}"
        )

    rows = _flatten_rows(results)
    _write_csv(output_directory / "raw.csv", rows, append=True)
    metadata["status"] = "complete"
    metadata["completed_at"] = _now()
    metadata["elapsed_seconds"] = time.perf_counter() - started
    metadata["completed_workers"] = len(results)
    metadata["raw_batches"] = len(rows)
    _write_json(output_directory / "metadata.json", metadata)
    return output_directory


def _reset_output_directory(output_directory: Path) -> None:
    for path in (
        output_directory / "raw.csv",
        output_directory / "metadata.json",
        output_directory / "summary.csv",
        output_directory / "table.md",
        output_directory / "table.tex",
        output_directory / "report.json",
        output_directory / "failures.json",
    ):
        if path.exists():
            path.unlink()
    plots_directory = output_directory / "plots"
    if plots_directory.exists():
        shutil.rmtree(plots_directory)


def _select_conditions(selected_names: tuple[str, ...]) -> tuple[Condition, ...]:
    available = {item.name: item for item in available_conditions()}
    if not selected_names:
        return tuple(available.values())
    unknown = sorted(set(selected_names) - set(available))
    if unknown:
        unavailable = {item.name for item in all_conditions() if not condition_available(item)}
        details = [
            f"{name} (optional dependency unavailable)" if name in unavailable else name for name in unknown
        ]
        raise ValueError("unknown/unavailable conditions: " + ", ".join(details))
    # Preserve caller order only for catalogue selection.  The actual schedule
    # is randomized deterministically below.
    return tuple(available[name] for name in selected_names)


def _worker_seed(seed: int, condition_name: str, worker_id: int) -> int:
    digest = hashlib.sha256(f"{seed}\0{condition_name}\0{worker_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") & 0x7FFF_FFFF


def _worker_environment(project_root: Path, worker_seed: int) -> dict[str, str]:
    environment = dict(os.environ)
    python_paths = [str(project_root), str(project_root / "src")]
    if environment.get("PYTHONPATH"):
        python_paths.append(environment["PYTHONPATH"])
    environment["PYTHONPATH"] = os.pathsep.join(python_paths)
    environment["PYTHONHASHSEED"] = str(worker_seed)
    environment.setdefault("PYTHONUNBUFFERED", "1")
    return environment


def _flatten_rows(results: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for result in results:
        metrics = {f"metric_{key}": value for key, value in dict(result.get("metrics", {})).items()}
        for source in result["rows"]:
            rows.append(
                {
                    **source,
                    "worker_pid": result["pid"],
                    **metrics,
                }
            )
    return rows


def _write_csv(path: Path, rows: list[dict[str, Any]], *, append: bool = False) -> None:
    if not rows:
        raise ValueError("cannot write an empty raw benchmark file")
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_rows: list[dict[str, Any]] = []
    if append and path.exists():
        with path.open(newline="", encoding="utf-8") as stream:
            reader = csv.DictReader(stream)
            existing_rows = list(reader)
    all_rows = [*existing_rows, *rows]
    extra = sorted(set().union(*(row.keys() for row in all_rows)) - set(_RAW_FIRST_FIELDS))
    fields = [*_RAW_FIRST_FIELDS, *extra]
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="raise")
        writer.writeheader()
        writer.writerows(all_rows)


def _write_json(path: Path, value: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    temporary.replace(path)


def collect_metadata(
    *,
    profile: BenchmarkProfile,
    seed: int,
    conditions: tuple[Condition, ...],
    schedule: list[dict[str, Any]],
) -> dict[str, Any]:
    """Collect enough context to interpret and reproduce an experiment."""

    project_root = Path(__file__).resolve().parents[2]
    return {
        "schema": HARNESS_SCHEMA,
        "created_at": _now(),
        "profile": profile.to_dict(),
        "seed": seed,
        "timer": {
            "wall": "time.perf_counter_ns",
            "wall_info": _clock_info("perf_counter"),
            "cpu": "time.process_time_ns",
            "cpu_info": _clock_info("process_time"),
        },
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "cpu_model": _cpu_model(),
            "logical_cpu_count": os.cpu_count(),
            "memory_bytes": _physical_memory(),
            "hostname": platform.node(),
        },
        "python": {
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "executable": sys.executable,
            "build": platform.python_build(),
            "compiler": platform.python_compiler(),
        },
        "software": {
            name: _distribution_version(name)
            for name in (
                "agentic-rv",
                "langgraph",
                "langchain-core",
                "mcp",
                "a2a-sdk",
                "reelay",
                "matplotlib",
            )
        },
        "optional_modules": {
            "langgraph": _module_available("langgraph"),
            "reelay": _module_available("reelay"),
            "matplotlib": _module_available("matplotlib"),
        },
        "repository": _repository_metadata(project_root),
        "environment": {key: os.environ.get(key) for key in ("LANG", "LC_ALL", "TZ", "PYTHONHASHSEED")},
        "conditions": [condition.to_dict() for condition in conditions],
        "skipped_conditions": [
            condition.to_dict() for condition in all_conditions() if not condition_available(condition)
        ],
        "schedule": schedule,
        "timing_boundary": (
            "Each batch times logical operations and case.settle(); setup, "
            "calibration, warm-up, snapshots, validation, and close are excluded."
        ),
    }


def _clock_info(name: str) -> dict[str, Any]:
    info = time.get_clock_info(name)
    return {
        "implementation": info.implementation,
        "monotonic": info.monotonic,
        "adjustable": info.adjustable,
        "resolution_seconds": info.resolution,
    }


def _distribution_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, AttributeError, ValueError):
        return False


def _repository_metadata(project_root: Path) -> dict[str, Any]:
    def command(*arguments: str) -> str | None:
        try:
            result = subprocess.run(
                ["git", *arguments],
                cwd=project_root,
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout.strip()

    status = command("status", "--porcelain")
    return {
        "root": str(project_root),
        "commit": command("rev-parse", "HEAD"),
        "branch": command("branch", "--show-current"),
        "dirty": bool(status) if status is not None else None,
    }


def _cpu_model() -> str | None:
    if platform.system() == "Darwin":
        try:
            result = subprocess.run(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                capture_output=True,
                text=True,
                timeout=2,
                check=True,
            )
            return result.stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            return None
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.exists():
        for line in cpuinfo.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.lower().startswith(("model name", "hardware")) and ":" in line:
                return line.split(":", 1)[1].strip()
    return platform.processor() or None


def _physical_memory() -> int | None:
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        pages = os.sysconf("SC_PHYS_PAGES")
    except (AttributeError, OSError, ValueError):
        return None
    return int(page_size) * int(pages)


def _now() -> str:
    return datetime.now(UTC).isoformat()
