"""Single-condition fresh-process benchmark worker."""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import random
import time
import traceback
from pathlib import Path
from typing import Any

try:
    import resource
except ImportError:  # pragma: no cover - available on research Linux/macOS hosts
    resource = None  # type: ignore[assignment]

from evaluation.benchmarks import HARNESS_SCHEMA
from evaluation.benchmarks.cases import BenchmarkCase, create_case
from evaluation.benchmarks.profiles import BenchmarkProfile
from evaluation.benchmarks.specs import get_condition


def _timed_batch(case: BenchmarkCase, loops: int) -> tuple[int, int]:
    """Measure operations plus settling work with wall and aggregate CPU clocks."""

    cpu_started = time.process_time_ns()
    wall_started = time.perf_counter_ns()
    for _ in range(loops):
        case.run_once()
    case.settle()
    wall_ns = time.perf_counter_ns() - wall_started
    cpu_ns = time.process_time_ns() - cpu_started
    return wall_ns, cpu_ns


def _calibrate(
    condition_name: str,
    profile: BenchmarkProfile,
    work_directory: Path,
) -> int:
    """Choose loops so one settled batch approaches the declared duration."""

    target_ns = max(1, int(profile.target_batch_ms * 1_000_000))
    loops = 1
    case = create_case(get_condition(condition_name), work_directory)
    try:
        # Prime lazy framework caches and the private runtime path before using
        # a probe to choose the steady-state batch size.  The measured case is
        # reconstructed below, so calibration never leaks state into results.
        _timed_batch(case, 1)
        for _ in range(12):
            elapsed_ns, _ = _timed_batch(case, loops)
            if elapsed_ns >= int(target_ns * 0.8) or loops >= profile.max_loops:
                return loops
            if elapsed_ns <= 0:
                loops = min(profile.max_loops, loops * 10)
                continue
            raw_scale = target_ns / elapsed_ns
            # A bounded multiplier converges without a single unexpectedly huge
            # allocation/trace batch when the one-loop probe is timer-limited.
            multiplier = min(10.0, max(2.0, raw_scale * 1.10))
            proposed = max(loops + 1, math.ceil(loops * multiplier))
            loops = min(profile.max_loops, proposed)
        return loops
    finally:
        case.close()


def _numeric_delta(
    before: dict[str, int | float | str | bool],
    after: dict[str, int | float | str | bool],
) -> dict[str, int | float]:
    result: dict[str, int | float] = {}
    for key in sorted(set(before) | set(after)):
        first = before.get(key, 0)
        second = after.get(key, 0)
        if (
            isinstance(first, (int, float))
            and not isinstance(first, bool)
            and isinstance(second, (int, float))
            and not isinstance(second, bool)
        ):
            result[key] = second - first
    return result


def _max_rss_kib() -> int:
    if resource is None:
        return 0
    value = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    # macOS reports bytes; Linux and the BSDs conventionally report KiB.
    return value // 1024 if platform.system() == "Darwin" else value


def execute_worker(specification: dict[str, Any], work_directory: Path) -> dict[str, Any]:
    """Execute a worker specification and return serializable raw results."""

    if specification.get("schema") != HARNESS_SCHEMA:
        raise ValueError("unsupported worker specification schema")
    condition_name = str(specification["condition"])
    condition = get_condition(condition_name)
    profile = BenchmarkProfile.from_dict(dict(specification["profile"]))
    worker_id = int(specification["worker_id"])
    order_index = int(specification["order_index"])
    seed = int(specification["seed"])
    random.seed(seed)

    loops = _calibrate(condition_name, profile, work_directory)
    case = create_case(condition, work_directory)
    rows: list[dict[str, int | float | str]] = []
    try:
        for _ in range(profile.warmup_batches):
            _timed_batch(case, loops)

        before = case.snapshot()
        for batch_index in range(profile.batches):
            wall_ns, cpu_ns = _timed_batch(case, loops)
            rows.append(
                {
                    "schema": HARNESS_SCHEMA,
                    "condition": condition.name,
                    "category": condition.category,
                    "baseline": condition.baseline or "",
                    "worker_id": worker_id,
                    "order_index": order_index,
                    "batch_index": batch_index,
                    "loops": loops,
                    "wall_ns": wall_ns,
                    "cpu_ns": cpu_ns,
                    "wall_ns_per_op": wall_ns / loops,
                    "cpu_ns_per_op": cpu_ns / loops,
                    "worker_seed": seed,
                }
            )
        after = case.snapshot()
        metrics = _numeric_delta(before, after)
    finally:
        case.close()

    measured_operations = loops * profile.batches
    metrics["measured_operations"] = measured_operations
    metrics["max_rss_kib"] = _max_rss_kib()
    _validate(condition_name, metrics, measured_operations)
    return {
        "schema": HARNESS_SCHEMA,
        "status": "ok",
        "condition": condition.to_dict(),
        "worker_id": worker_id,
        "order_index": order_index,
        "loops": loops,
        "rows": rows,
        "metrics": metrics,
        "pid": os.getpid(),
    }


def _validate(
    condition_name: str,
    metrics: dict[str, int | float],
    measured_operations: int,
) -> None:
    """Make benchmark correctness a prerequisite for reporting performance."""

    if condition_name == "intervention.block":
        if int(metrics.get("side_effects", -1)) != 0:
            raise AssertionError("blocked benchmark executed the guarded side effect")
        if int(metrics.get("blocked_operations", -1)) != measured_operations:
            raise AssertionError("not every rejected operation was observed as blocked")
    elif condition_name.startswith("langgraph.tool.") or condition_name == "intervention.allow":
        if int(metrics.get("side_effects", -1)) != measured_operations:
            raise AssertionError("permitted guarded-tool benchmark lost a side effect")
    elif condition_name.startswith("langgraph.graph."):
        if int(metrics.get("graph_invocations", -1)) != measured_operations:
            raise AssertionError("LangGraph benchmark invocation count mismatch")
    elif condition_name.startswith("reelay."):
        if int(metrics.get("reelay_updates", -1)) != measured_operations:
            raise AssertionError("Reelay benchmark update count mismatch")
        if (
            condition_name == "reelay.direct"
            and int(metrics.get("reelay_satisfied", -1)) != measured_operations
        ):
            raise AssertionError("direct Reelay benchmark returned a non-satisfied verdict")
        if (
            condition_name == "reelay.agentic_rv"
            and int(metrics.get("reelay_history_steps", -1)) != measured_operations
        ):
            raise AssertionError("Agentic-RV Reelay history length mismatch")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--work-directory", type=Path, required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.work_directory.mkdir(parents=True, exist_ok=True)
    try:
        specification = json.loads(args.spec.read_text(encoding="utf-8"))
        result = execute_worker(specification, args.work_directory)
    except BaseException as exc:
        result = {
            "schema": HARNESS_SCHEMA,
            "status": "error",
            "error_type": type(exc).__name__,
            "error": str(exc),
            "traceback": traceback.format_exc(),
        }
        args.output.write_text(
            json.dumps(result, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return 1
    args.output.write_text(
        json.dumps(result, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
