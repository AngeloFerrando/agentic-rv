"""Command-line interface for reproducible Agentic-RV measurements."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from evaluation.benchmarks.coordinator import run_benchmarks
from evaluation.benchmarks.profiles import PROFILES, resolve_profile
from evaluation.benchmarks.reporting import generate_report
from evaluation.benchmarks.specs import all_conditions, condition_available

DEFAULT_SEED = 20_260_723


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m evaluation.benchmarks",
        description=("Fresh-process quantitative evaluation and paper-artifact reporting for Agentic-RV."),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run = subparsers.add_parser(
        "run",
        help="execute randomized fresh-process workers and generate reports",
    )
    run.add_argument("--profile", choices=tuple(PROFILES), default="quick")
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--seed", type=int, default=DEFAULT_SEED)
    run.add_argument(
        "--conditions",
        default="",
        help=(
            "comma-separated condition names; empty selects every available "
            "condition (use the list command to inspect them)"
        ),
    )
    run.add_argument("--workers", type=int)
    run.add_argument("--warmup-batches", type=int)
    run.add_argument("--batches", type=int)
    run.add_argument("--target-batch-ms", type=float)
    run.add_argument("--bootstrap-resamples", type=int)
    run.add_argument("--worker-timeout-seconds", type=float, default=600.0)

    report = subparsers.add_parser(
        "report",
        help="regenerate summaries, tables, and optional plots from raw.csv",
    )
    report.add_argument(
        "--input",
        type=Path,
        required=True,
        help="evaluation output directory or its raw.csv",
    )
    report.add_argument("--bootstrap-resamples", type=int)

    subparsers.add_parser("list", help="list declared conditions and availability")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "list":
        for condition in all_conditions():
            marker = "available" if condition_available(condition) else "unavailable"
            dependency = (
                f"; optional={condition.optional_dependency}" if condition.optional_dependency else ""
            )
            print(f"{condition.name}\t{marker}{dependency}\t{condition.description}")
        return 0

    if args.command == "report":
        result = generate_report(
            args.input.resolve(),
            bootstrap_resamples=args.bootstrap_resamples,
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0

    profile = resolve_profile(
        args.profile,
        workers=args.workers,
        warmup_batches=args.warmup_batches,
        batches=args.batches,
        target_batch_ms=args.target_batch_ms,
        bootstrap_resamples=args.bootstrap_resamples,
    )
    selected_names = tuple(name.strip() for name in args.conditions.split(",") if name.strip())
    directory = run_benchmarks(
        profile=profile,
        output_directory=args.output,
        seed=args.seed,
        selected_names=selected_names,
        worker_timeout_seconds=args.worker_timeout_seconds,
    )
    result = generate_report(
        directory,
        bootstrap_resamples=profile.bootstrap_resamples,
    )
    print(
        json.dumps(
            {
                "output": str(directory),
                "profile": profile.to_dict(),
                "report": result,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0
