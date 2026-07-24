from __future__ import annotations

import pytest
from evaluation.benchmarks import specs
from evaluation.benchmarks.profiles import PROFILES, resolve_profile
from evaluation.benchmarks.specs import all_conditions, available_conditions


def test_required_condition_families_are_declared() -> None:
    names = {condition.name for condition in all_conditions()}
    assert "direct.callable" in names
    assert {f"langgraph.tool.m{count}" for count in (0, 1, 2, 4, 8)} <= names
    assert {
        "trace.off",
        "trace.buffered",
        "trace.flush",
        "intervention.allow",
        "intervention.block",
        "langgraph.graph.native",
        "langgraph.graph.proxy0",
        "langgraph.graph.proxy1",
        "reelay.direct",
        "reelay.agentic_rv",
    } <= names
    assert any(name.startswith("payload.header.") for name in names)
    assert any(name.startswith("payload.full.") for name in names)
    assert any(name.startswith("payload.hash.") for name in names)

    available_names = {condition.name for condition in available_conditions()}
    assert "direct.callable" in available_names
    assert "intervention.block" in available_names


def test_profiles_have_distinct_exploratory_and_paper_budgets() -> None:
    quick = PROFILES["quick"]
    paper = PROFILES["paper"]
    assert paper.workers > quick.workers
    assert paper.target_batch_ms > quick.target_batch_ms
    assert paper.bootstrap_resamples > quick.bootstrap_resamples

    overridden = resolve_profile(
        "quick",
        workers=1,
        warmup_batches=0,
        batches=1,
        target_batch_ms=1.0,
        bootstrap_resamples=25,
    )
    assert overridden.workers == 1
    assert overridden.warmup_batches == 0
    assert overridden.batches == 1
    assert overridden.target_batch_ms == 1.0
    assert overridden.bootstrap_resamples == 25

    with pytest.raises(ValueError, match="unknown profile"):
        resolve_profile("missing")


def test_reelay_conditions_require_the_reviewed_external_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    condition = next(item for item in all_conditions() if item.name == "reelay.direct")
    monkeypatch.setattr(specs, "dependency_available", lambda _name: True)
    monkeypatch.setattr(specs.importlib.metadata, "version", lambda _name: "24.0.0")
    assert not specs.condition_available(condition)

    monkeypatch.setattr(specs.importlib.metadata, "version", lambda _name: "25.0.0")
    assert specs.condition_available(condition)
