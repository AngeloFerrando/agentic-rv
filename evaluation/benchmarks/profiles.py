"""Declared benchmark profiles and explicit command-line overrides."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Any


@dataclass(frozen=True, slots=True)
class BenchmarkProfile:
    """Execution budget for every condition.

    A worker process owns one condition and one independent replicate.  Batches
    within that process are lower-level repeated measurements, not independent
    workers.
    """

    name: str
    workers: int
    warmup_batches: int
    batches: int
    target_batch_ms: float
    bootstrap_resamples: int
    max_loops: int = 1_000_000

    def __post_init__(self) -> None:
        if self.workers < 1:
            raise ValueError("workers must be positive")
        if self.warmup_batches < 0:
            raise ValueError("warmup_batches must be non-negative")
        if self.batches < 1:
            raise ValueError("batches must be positive")
        if self.target_batch_ms <= 0:
            raise ValueError("target_batch_ms must be positive")
        if self.bootstrap_resamples < 1:
            raise ValueError("bootstrap_resamples must be positive")
        if self.max_loops < 1:
            raise ValueError("max_loops must be positive")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> BenchmarkProfile:
        return cls(
            name=str(value["name"]),
            workers=int(value["workers"]),
            warmup_batches=int(value["warmup_batches"]),
            batches=int(value["batches"]),
            target_batch_ms=float(value["target_batch_ms"]),
            bootstrap_resamples=int(value["bootstrap_resamples"]),
            max_loops=int(value.get("max_loops", 1_000_000)),
        )


PROFILES: dict[str, BenchmarkProfile] = {
    # The quick profile exercises every available condition.  Its estimates are
    # useful for smoke checks and exploratory work, not final paper claims.
    "quick": BenchmarkProfile(
        name="quick",
        workers=2,
        warmup_batches=1,
        batches=2,
        target_batch_ms=10.0,
        bootstrap_resamples=1_000,
    ),
    # Twenty fresh processes and process-cluster confidence intervals form the
    # default paper profile.  See METHODOLOGY.md before changing these values.
    "paper": BenchmarkProfile(
        name="paper",
        workers=20,
        warmup_batches=3,
        batches=5,
        target_batch_ms=200.0,
        bootstrap_resamples=10_000,
    ),
}


def resolve_profile(
    name: str,
    *,
    workers: int | None = None,
    warmup_batches: int | None = None,
    batches: int | None = None,
    target_batch_ms: float | None = None,
    bootstrap_resamples: int | None = None,
) -> BenchmarkProfile:
    """Return a named profile with explicit research/debug overrides."""

    try:
        profile = PROFILES[name]
    except KeyError as exc:
        raise ValueError(f"unknown profile {name!r}") from exc
    return replace(
        profile,
        workers=workers if workers is not None else profile.workers,
        warmup_batches=(warmup_batches if warmup_batches is not None else profile.warmup_batches),
        batches=batches if batches is not None else profile.batches,
        target_batch_ms=(target_batch_ms if target_batch_ms is not None else profile.target_batch_ms),
        bootstrap_resamples=(
            bootstrap_resamples if bootstrap_resamples is not None else profile.bootstrap_resamples
        ),
    )
