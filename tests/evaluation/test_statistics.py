from __future__ import annotations

import pytest
from evaluation.benchmarks.statistics import (
    arithmetic_mean,
    bootstrap_worker_mean,
    paired_worker_overhead,
    quantile,
)


def test_basic_statistics_are_well_defined() -> None:
    assert arithmetic_mean((1.0, 2.0, 3.0)) == 2.0
    assert quantile((1.0, 2.0, 3.0), 0.5) == 2.0
    assert quantile((0.0, 10.0), 0.25) == 2.5

    with pytest.raises(ValueError, match="at least one"):
        arithmetic_mean(())
    with pytest.raises(ValueError, match=r"\[0, 1\]"):
        quantile((1.0,), 1.1)


def test_worker_cluster_bootstrap_is_reproducible() -> None:
    clusters = {0: (10.0, 12.0), 1: (20.0, 22.0), 2: (14.0, 16.0)}
    first = bootstrap_worker_mean(clusters, resamples=500, seed=7)
    second = bootstrap_worker_mean(clusters, resamples=500, seed=7)

    assert first == second
    assert first.value == pytest.approx(47 / 3)
    assert first.ci95_low <= first.value <= first.ci95_high


def test_paired_overhead_uses_ratio_of_matched_worker_means() -> None:
    baseline = {0: (9.0, 11.0), 1: (19.0, 21.0)}
    treatment = {0: (14.0, 16.0), 1: (29.0, 31.0)}
    estimate = paired_worker_overhead(
        treatment,
        baseline,
        resamples=500,
        seed=11,
    )

    assert estimate.pair_count == 2
    assert estimate.absolute.value == 7.5
    assert estimate.percent.value == 50.0
    assert estimate.absolute.ci95_low <= 7.5 <= estimate.absolute.ci95_high
    assert estimate.percent.ci95_low <= 50.0 <= estimate.percent.ci95_high


def test_single_worker_interval_degenerates_explicitly() -> None:
    estimate = bootstrap_worker_mean({0: (10.0, 14.0)}, resamples=10, seed=1)
    assert estimate.value == 12.0
    assert estimate.ci95_low == 12.0
    assert estimate.ci95_high == 12.0
