"""Generate paper-friendly summaries, tables, and optional plots."""

from __future__ import annotations

import csv
import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from evaluation.benchmarks import HARNESS_SCHEMA
from evaluation.benchmarks.statistics import (
    arithmetic_mean,
    bootstrap_worker_mean,
    paired_worker_overhead,
    quantile,
)

_SUMMARY_FIELDS = (
    "condition",
    "category",
    "baseline",
    "worker_count",
    "batch_count",
    "measured_operations",
    "mean_wall_ns_per_op",
    "wall_ci95_low",
    "wall_ci95_high",
    "median_wall_ns_per_op",
    "p95_wall_ns_per_op",
    "mean_cpu_ns_per_op",
    "cpu_ci95_low",
    "cpu_ci95_high",
    "throughput_ops_s",
    "events_per_op",
    "responses_per_op",
    "decisions_per_op",
    "trace_bytes_per_op",
    "mean_max_rss_kib",
    "overhead_wall_ns_per_op",
    "overhead_wall_ci95_low",
    "overhead_wall_ci95_high",
    "overhead_percent",
    "overhead_percent_ci95_low",
    "overhead_percent_ci95_high",
    "paired_workers",
)


def generate_report(
    input_path: Path,
    *,
    bootstrap_resamples: int | None = None,
) -> dict[str, Any]:
    """Regenerate all derived artifacts from immutable raw rows."""

    directory = input_path if input_path.is_dir() else input_path.parent
    raw_path = input_path if input_path.is_file() else directory / "raw.csv"
    metadata_path = directory / "metadata.json"
    if not raw_path.exists():
        raise FileNotFoundError(f"raw benchmark data not found: {raw_path}")
    if not metadata_path.exists():
        raise FileNotFoundError(f"benchmark metadata not found: {metadata_path}")

    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    if metadata.get("schema") != HARNESS_SCHEMA:
        raise ValueError("unsupported evaluation metadata schema")
    configured = int(metadata["profile"]["bootstrap_resamples"])
    resamples = bootstrap_resamples if bootstrap_resamples is not None else configured
    if resamples < 1:
        raise ValueError("bootstrap resamples must be positive")
    seed = int(metadata["seed"])

    rows = _read_raw(raw_path)
    summaries = summarize(rows, resamples=resamples, seed=seed)
    _write_summary_csv(directory / "summary.csv", summaries)
    (directory / "table.md").write_text(
        _markdown_table(summaries, metadata, resamples),
        encoding="utf-8",
    )
    (directory / "table.tex").write_text(
        _latex_table(summaries),
        encoding="utf-8",
    )
    plot_files, plot_status = _generate_plots(directory / "plots", summaries)
    report_metadata = {
        "schema": HARNESS_SCHEMA,
        "generated_at": datetime.now(UTC).isoformat(),
        "source": str(raw_path),
        "bootstrap_resamples": resamples,
        "bootstrap_unit": "fresh worker process",
        "summary_rows": len(summaries),
        "plots": [str(path.relative_to(directory)) for path in plot_files],
        "plot_status": plot_status,
    }
    (directory / "report.json").write_text(
        json.dumps(report_metadata, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return report_metadata


def _read_raw(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    if not rows:
        raise ValueError("raw benchmark data is empty")
    if any(row.get("schema") != HARNESS_SCHEMA for row in rows):
        raise ValueError("raw benchmark data contains an unsupported schema")
    return rows


def summarize(
    rows: list[dict[str, str]],
    *,
    resamples: int,
    seed: int,
) -> list[dict[str, Any]]:
    """Summarize batches using worker clusters and matched baseline indices."""

    grouped: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        grouped[row["condition"]].append(row)

    wall_clusters: dict[str, dict[int, list[float]]] = {}
    summaries: dict[str, dict[str, Any]] = {}
    for condition in sorted(grouped):
        condition_rows = grouped[condition]
        wall = _clusters(condition_rows, "wall_ns_per_op")
        cpu = _clusters(condition_rows, "cpu_ns_per_op")
        wall_clusters[condition] = wall
        wall_estimate = bootstrap_worker_mean(
            wall,
            resamples=resamples,
            seed=_derived_seed(seed, condition, "wall"),
        )
        cpu_estimate = bootstrap_worker_mean(
            cpu,
            resamples=resamples,
            seed=_derived_seed(seed, condition, "cpu"),
        )
        all_wall = [value for values in wall.values() for value in values]
        first_by_worker = _first_row_by_worker(condition_rows)
        measured_operations = sum(
            _int_metric(row, "metric_measured_operations") for row in first_by_worker.values()
        )
        summary: dict[str, Any] = {
            "condition": condition,
            "category": condition_rows[0]["category"],
            "baseline": condition_rows[0].get("baseline", ""),
            "worker_count": len(wall),
            "batch_count": len(condition_rows),
            "measured_operations": measured_operations,
            "mean_wall_ns_per_op": wall_estimate.value,
            "wall_ci95_low": wall_estimate.ci95_low,
            "wall_ci95_high": wall_estimate.ci95_high,
            "median_wall_ns_per_op": quantile(all_wall, 0.5),
            "p95_wall_ns_per_op": quantile(all_wall, 0.95),
            "mean_cpu_ns_per_op": cpu_estimate.value,
            "cpu_ci95_low": cpu_estimate.ci95_low,
            "cpu_ci95_high": cpu_estimate.ci95_high,
            "throughput_ops_s": 1_000_000_000 / wall_estimate.value,
            "events_per_op": _metric_per_operation(first_by_worker, "metric_events"),
            "responses_per_op": _metric_per_operation(first_by_worker, "metric_monitor_responses"),
            "decisions_per_op": _metric_per_operation(first_by_worker, "metric_decisions"),
            "trace_bytes_per_op": _metric_per_operation(first_by_worker, "metric_trace_bytes"),
            "mean_max_rss_kib": _mean_metric(first_by_worker, "metric_max_rss_kib"),
            "overhead_wall_ns_per_op": "",
            "overhead_wall_ci95_low": "",
            "overhead_wall_ci95_high": "",
            "overhead_percent": "",
            "overhead_percent_ci95_low": "",
            "overhead_percent_ci95_high": "",
            "paired_workers": "",
        }
        summaries[condition] = summary

    for condition, summary in summaries.items():
        baseline = str(summary["baseline"])
        if not baseline or baseline not in wall_clusters:
            continue
        overhead = paired_worker_overhead(
            wall_clusters[condition],
            wall_clusters[baseline],
            resamples=resamples,
            seed=_derived_seed(seed, condition, baseline, "paired"),
        )
        summary.update(
            {
                "overhead_wall_ns_per_op": overhead.absolute.value,
                "overhead_wall_ci95_low": overhead.absolute.ci95_low,
                "overhead_wall_ci95_high": overhead.absolute.ci95_high,
                "overhead_percent": overhead.percent.value,
                "overhead_percent_ci95_low": overhead.percent.ci95_low,
                "overhead_percent_ci95_high": overhead.percent.ci95_high,
                "paired_workers": overhead.pair_count,
            }
        )
    return [summaries[name] for name in sorted(summaries)]


def _clusters(
    rows: list[dict[str, str]],
    field: str,
) -> dict[int, list[float]]:
    result: dict[int, list[float]] = defaultdict(list)
    for row in rows:
        result[int(row["worker_id"])].append(float(row[field]))
    return dict(result)


def _first_row_by_worker(
    rows: list[dict[str, str]],
) -> dict[int, dict[str, str]]:
    result: dict[int, dict[str, str]] = {}
    for row in rows:
        result.setdefault(int(row["worker_id"]), row)
    return result


def _int_metric(row: dict[str, str], field: str) -> int:
    raw = row.get(field, "")
    return int(float(raw)) if raw else 0


def _metric_per_operation(
    rows: dict[int, dict[str, str]],
    field: str,
) -> float:
    numerator = sum(_int_metric(row, field) for row in rows.values())
    denominator = sum(_int_metric(row, "metric_measured_operations") for row in rows.values())
    return numerator / denominator if denominator else 0.0


def _mean_metric(
    rows: dict[int, dict[str, str]],
    field: str,
) -> float:
    values = [float(row[field]) for row in rows.values() if row.get(field, "") != ""]
    return arithmetic_mean(values) if values else 0.0


def _derived_seed(seed: int, *parts: str) -> int:
    digest = hashlib.sha256((str(seed) + "\0" + "\0".join(parts)).encode()).digest()
    return int.from_bytes(digest[:8], "big")


def _write_summary_csv(path: Path, summaries: list[dict[str, Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=_SUMMARY_FIELDS)
        writer.writeheader()
        writer.writerows(summaries)


def _markdown_table(
    summaries: list[dict[str, Any]],
    metadata: dict[str, Any],
    resamples: int,
) -> str:
    lines = [
        "# Agentic-RV quantitative evaluation",
        "",
        (
            f"Profile: `{metadata['profile']['name']}`; "
            f"seed: `{metadata['seed']}`; worker-cluster bootstrap resamples: "
            f"`{resamples}`."
        ),
        "",
        "Times are settled wall-clock microseconds per logical operation. "
        "Intervals are 95% worker-cluster bootstrap confidence intervals.",
        "",
        "| Condition | Workers | Mean µs/op [95% CI] | Batch p95 µs/op | Throughput op/s | "
        "Events/op | Paired overhead |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for summary in summaries:
        mean_us = float(summary["mean_wall_ns_per_op"]) / 1_000
        low_us = float(summary["wall_ci95_low"]) / 1_000
        high_us = float(summary["wall_ci95_high"]) / 1_000
        p95_us = float(summary["p95_wall_ns_per_op"]) / 1_000
        overhead = summary["overhead_percent"]
        overhead_text = (
            "—"
            if overhead == ""
            else (
                f"{float(overhead):+.1f}% "
                f"[{float(summary['overhead_percent_ci95_low']):+.1f}, "
                f"{float(summary['overhead_percent_ci95_high']):+.1f}]"
            )
        )
        lines.append(
            f"| `{summary['condition']}` | {summary['worker_count']} | "
            f"{mean_us:.3f} [{low_us:.3f}, {high_us:.3f}] | {p95_us:.3f} | "
            f"{float(summary['throughput_ops_s']):,.1f} | "
            f"{float(summary['events_per_op']):.2f} | {overhead_text} |"
        )
    lines.extend(
        [
            "",
            "Paired overhead uses equal worker indices from the treatment and "
            "the named baseline, with each condition executed in a separate fresh process. "
            "See `METHODOLOGY.md` for boundaries and interpretation.",
            "",
        ]
    )
    return "\n".join(lines)


def _latex_table(summaries: list[dict[str, Any]]) -> str:
    lines = [
        "% Generated by python -m evaluation.benchmarks report",
        "\\begin{tabular}{lrrrr}",
        "\\toprule",
        "Condition & Mean $\\mu$s/op & 95\\% CI & Batch p95 $\\mu$s/op & Overhead \\\\",
        "\\midrule",
    ]
    for summary in summaries:
        mean_us = float(summary["mean_wall_ns_per_op"]) / 1_000
        low_us = float(summary["wall_ci95_low"]) / 1_000
        high_us = float(summary["wall_ci95_high"]) / 1_000
        p95_us = float(summary["p95_wall_ns_per_op"]) / 1_000
        overhead = summary["overhead_percent"]
        overhead_text = "--" if overhead == "" else f"{float(overhead):+.1f}\\%"
        lines.append(
            f"\\texttt{{{_latex_escape(str(summary['condition']))}}} & "
            f"{mean_us:.3f} & [{low_us:.3f}, {high_us:.3f}] & "
            f"{p95_us:.3f} & {overhead_text} \\\\"
        )
    lines.extend(["\\bottomrule", "\\end{tabular}", ""])
    return "\n".join(lines)


def _latex_escape(value: str) -> str:
    return (
        value.replace("\\", "\\textbackslash{}")
        .replace("_", "\\_")
        .replace("%", "\\%")
        .replace("&", "\\&")
        .replace("#", "\\#")
    )


def _generate_plots(
    plot_directory: Path,
    summaries: list[dict[str, Any]],
) -> tuple[list[Path], str]:
    plot_directory.mkdir(parents=True, exist_ok=True)
    skipped = plot_directory / "SKIPPED.txt"
    skipped.unlink(missing_ok=True)
    # Plots are derived artifacts.  Clear files from an earlier report so a
    # changed dependency/condition set cannot disagree with report.json.
    for pattern in ("*.png", "*.pdf"):
        for stale in plot_directory.glob(pattern):
            stale.unlink()
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except (ImportError, RuntimeError) as exc:
        skipped.write_text(
            "Plots were skipped because optional matplotlib could not be loaded: "
            f"{type(exc).__name__}: {exc}\n",
            encoding="utf-8",
        )
        return [], "skipped: matplotlib unavailable"

    files: list[Path] = []
    by_name = {str(item["condition"]): item for item in summaries}

    scaling = [item for name, item in by_name.items() if name.startswith("langgraph.tool.m")]
    if scaling:
        scaling.sort(key=lambda item: int(str(item["condition"]).rsplit("m", 1)[1]))
        figure, axis = plt.subplots(figsize=(5.6, 3.4))
        x = [int(str(item["condition"]).rsplit("m", 1)[1]) for item in scaling]
        y = [float(item["mean_wall_ns_per_op"]) / 1_000 for item in scaling]
        low = [float(item["wall_ci95_low"]) / 1_000 for item in scaling]
        high = [float(item["wall_ci95_high"]) / 1_000 for item in scaling]
        axis.errorbar(
            x,
            y,
            yerr=[
                [max(0.0, center - lower) for center, lower in zip(y, low, strict=True)],
                [max(0.0, upper - center) for center, upper in zip(y, high, strict=True)],
            ],
            marker="o",
            capsize=3,
        )
        axis.set_xlabel("Immediate held monitors")
        axis.set_ylabel("Settled wall time (µs/op)")
        axis.grid(alpha=0.25)
        files.extend(_save_figure(figure, plot_directory / "monitor_scaling", plt))

    payload = [item for name, item in by_name.items() if name.startswith("payload.")]
    if payload:
        figure, axis = plt.subplots(figsize=(5.8, 3.6))
        for projection in ("miss", "header", "full", "hash"):
            selected = [item for item in payload if str(item["condition"]).split(".")[1] == projection]
            selected.sort(key=lambda item: _payload_size(str(item["condition"])))
            if not selected:
                continue
            x = [_payload_size(str(item["condition"])) + 1 for item in selected]
            y = [float(item["mean_wall_ns_per_op"]) / 1_000 for item in selected]
            low = [float(item["wall_ci95_low"]) / 1_000 for item in selected]
            high = [float(item["wall_ci95_high"]) / 1_000 for item in selected]
            axis.errorbar(
                x,
                y,
                yerr=[
                    [max(0.0, center - lower) for center, lower in zip(y, low, strict=True)],
                    [max(0.0, upper - center) for center, upper in zip(y, high, strict=True)],
                ],
                marker="o",
                capsize=3,
                label=projection,
            )
        axis.set_xscale("log", base=2)
        axis.set_xlabel("Payload bytes (+1 for log scale)")
        axis.set_ylabel("Settled wall time (µs/op)")
        axis.grid(alpha=0.25)
        axis.legend(frameon=False)
        files.extend(_save_figure(figure, plot_directory / "payload_projection", plt))

    for category, stem, title, order in (
        ("trace", "trace_modes", "Trace mode", ("off", "buffered", "flush")),
        (
            "langgraph_graph",
            "langgraph_graph",
            "LangGraph condition",
            ("native", "proxy0", "proxy1"),
        ),
        ("intervention", "intervention", "Intervention", ("allow", "block")),
        ("reelay", "reelay_integration", "Reelay condition", ("direct", "agentic_rv")),
    ):
        selected = [item for item in summaries if item["category"] == category]
        if len(selected) < 2:
            continue
        rank = {label: index for index, label in enumerate(order)}
        selected.sort(key=lambda item: rank.get(str(item["condition"]).split(".")[-1], len(rank)))
        figure, axis = plt.subplots(figsize=(5.8, 3.6))
        labels = [str(item["condition"]).split(".")[-1] for item in selected]
        values = [float(item["mean_wall_ns_per_op"]) / 1_000 for item in selected]
        low = [float(item["wall_ci95_low"]) / 1_000 for item in selected]
        high = [float(item["wall_ci95_high"]) / 1_000 for item in selected]
        axis.bar(
            labels,
            values,
            color="#4472C4",
            yerr=[
                [max(0.0, center - lower) for center, lower in zip(values, low, strict=True)],
                [max(0.0, upper - center) for center, upper in zip(values, high, strict=True)],
            ],
            capsize=3,
        )
        axis.set_xlabel(title)
        if category == "reelay":
            axis.set_yscale("log")
            axis.set_ylabel("Settled wall time (µs/op, log scale)")
        else:
            axis.set_ylabel("Settled wall time (µs/op)")
        axis.grid(axis="y", alpha=0.25)
        files.extend(_save_figure(figure, plot_directory / stem, plt))
    return files, "generated"


def _payload_size(condition_name: str) -> int:
    suffix = condition_name.rsplit(".", 1)[1]
    if not suffix.endswith("b"):
        raise ValueError(f"cannot parse payload size from {condition_name!r}")
    return int(suffix[:-1])


def _save_figure(figure: Any, base: Path, pyplot: Any) -> list[Path]:
    figure.tight_layout()
    paths = [base.with_suffix(".png"), base.with_suffix(".pdf")]
    figure.savefig(paths[0], dpi=180)
    figure.savefig(paths[1])
    pyplot.close(figure)
    return paths
