"""Small, reproducible worker-cluster statistics without third-party packages."""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Estimate:
    value: float
    ci95_low: float
    ci95_high: float


@dataclass(frozen=True, slots=True)
class PairedEstimate:
    absolute: Estimate
    percent: Estimate
    pair_count: int


def arithmetic_mean(values: Sequence[float]) -> float:
    if not values:
        raise ValueError("mean requires at least one value")
    return math.fsum(values) / len(values)


def quantile(values: Sequence[float], probability: float) -> float:
    """Linear-interpolated empirical quantile."""

    if not values:
        raise ValueError("quantile requires at least one value")
    if not 0 <= probability <= 1:
        raise ValueError("probability must lie in [0, 1]")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = probability * (len(ordered) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] * (1 - fraction) + ordered[upper] * fraction


def worker_means(clusters: Mapping[int, Sequence[float]]) -> dict[int, float]:
    if not clusters:
        raise ValueError("at least one worker cluster is required")
    return {worker_id: arithmetic_mean(tuple(values)) for worker_id, values in clusters.items()}


def bootstrap_worker_mean(
    clusters: Mapping[int, Sequence[float]],
    *,
    resamples: int,
    seed: int,
) -> Estimate:
    """Bootstrap a mean by resampling independent worker clusters.

    Every worker contributes its batch mean once, so a calibrated worker with
    more inner loops does not receive additional statistical weight.
    """

    if resamples < 1:
        raise ValueError("resamples must be positive")
    means = tuple(worker_means(clusters).values())
    point = arithmetic_mean(means)
    if len(means) == 1:
        return Estimate(point, point, point)
    generator = random.Random(seed)
    draws = [arithmetic_mean(tuple(generator.choice(means) for _ in means)) for _ in range(resamples)]
    return Estimate(
        point,
        quantile(draws, 0.025),
        quantile(draws, 0.975),
    )


def paired_worker_overhead(
    treatment: Mapping[int, Sequence[float]],
    baseline: Mapping[int, Sequence[float]],
    *,
    resamples: int,
    seed: int,
) -> PairedEstimate:
    """Estimate absolute and relative overhead using matched worker indices."""

    if resamples < 1:
        raise ValueError("resamples must be positive")
    treatment_means = worker_means(treatment)
    baseline_means = worker_means(baseline)
    identifiers = tuple(sorted(set(treatment_means) & set(baseline_means)))
    if not identifiers:
        raise ValueError("treatment and baseline have no matched workers")

    treatment_point = arithmetic_mean(tuple(treatment_means[worker] for worker in identifiers))
    baseline_point = arithmetic_mean(tuple(baseline_means[worker] for worker in identifiers))
    absolute_point = treatment_point - baseline_point
    percent_point = _relative_percent(treatment_point, baseline_point)

    if len(identifiers) == 1:
        absolute = Estimate(absolute_point, absolute_point, absolute_point)
        percent = Estimate(percent_point, percent_point, percent_point)
        return PairedEstimate(absolute, percent, 1)

    generator = random.Random(seed)
    absolute_draws: list[float] = []
    percent_draws: list[float] = []
    for _ in range(resamples):
        selected = tuple(generator.choice(identifiers) for _ in identifiers)
        treatment_draw = arithmetic_mean(tuple(treatment_means[worker] for worker in selected))
        baseline_draw = arithmetic_mean(tuple(baseline_means[worker] for worker in selected))
        absolute_draws.append(treatment_draw - baseline_draw)
        percent_draws.append(_relative_percent(treatment_draw, baseline_draw))
    return PairedEstimate(
        Estimate(
            absolute_point,
            quantile(absolute_draws, 0.025),
            quantile(absolute_draws, 0.975),
        ),
        Estimate(
            percent_point,
            quantile(percent_draws, 0.025),
            quantile(percent_draws, 0.975),
        ),
        len(identifiers),
    )


def _relative_percent(treatment: float, baseline: float) -> float:
    if baseline <= 0:
        raise ValueError("relative overhead requires a positive baseline")
    return (treatment / baseline - 1.0) * 100.0
