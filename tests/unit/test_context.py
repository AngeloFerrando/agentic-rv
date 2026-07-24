from __future__ import annotations

import sys
from types import ModuleType
from typing import Any

import pytest

from agentic_rv.context import RuntimeContext, bind_context, current_context
from agentic_rv.models import Correlation, Scope


def test_bound_context_is_nested_and_restored() -> None:
    outer = RuntimeContext(
        scope=Scope(trace_id="outer"),
        correlation=Correlation(operation_id="outer-op"),
    )
    inner = RuntimeContext(
        scope=Scope(trace_id="inner"),
        correlation=Correlation(operation_id="inner-op"),
    )

    assert current_context(discover_langgraph=False) == RuntimeContext()
    with bind_context(outer) as bound:
        assert bound is outer
        assert current_context() is outer
        with bind_context(inner):
            assert current_context() is inner
        assert current_context() is outer
    assert current_context(discover_langgraph=False) == RuntimeContext()


def test_explicit_context_prevents_langgraph_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected() -> Any:
        raise AssertionError("explicit context should win")

    _install_langgraph_config(monkeypatch, unexpected)
    context = RuntimeContext(scope=Scope(trace_id="explicit"))

    with bind_context(context):
        assert current_context() is context


def test_langgraph_context_is_discovered_from_active_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_langgraph_config(
        monkeypatch,
        lambda: {
            "configurable": {
                "thread_id": 42,
                "checkpoint_ns": "root|research|",
                "__pregel_task_id": "task-7",
            },
            "metadata": {
                "langgraph_node": "tools",
                "langgraph_step": 3,
                "langgraph_triggers": ["route:a"],
            },
        },
    )

    context = current_context()

    assert context.scope == Scope(
        trace_id="42",
        run_id="task-7",
        path=("root", "research"),
        node="tools",
        branch="task-7",
    )
    assert context.correlation.operation_id == "task-7"
    assert context.correlation.protocol_ids == {
        "langgraph_task_id": "task-7",
        "langgraph_step": 3,
        "langgraph_triggers": ("route:a",),
    }


def test_langgraph_discovery_supports_fallback_keys_and_partial_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_langgraph_config(
        monkeypatch,
        lambda: {
            "configurable": {"task_id": "fallback-task"},
            "metadata": {"node": "fallback-node"},
        },
    )

    context = current_context()

    assert context.scope.run_id == "fallback-task"
    assert context.scope.node == "fallback-node"
    assert context.scope.trace_id is None
    assert context.correlation.protocol_ids == {"langgraph_task_id": "fallback-task"}


@pytest.mark.parametrize(
    "get_config",
    [
        lambda: {},
        lambda: {"configurable": [], "metadata": "not-a-mapping"},
        lambda: (_ for _ in ()).throw(RuntimeError("outside graph execution")),
    ],
)
def test_langgraph_discovery_falls_back_to_empty_context(
    monkeypatch: pytest.MonkeyPatch,
    get_config: Any,
) -> None:
    _install_langgraph_config(monkeypatch, get_config)
    assert current_context() == RuntimeContext()


def test_langgraph_discovery_can_be_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_langgraph_config(
        monkeypatch,
        lambda: {"configurable": {"thread_id": "hidden"}},
    )

    assert current_context(discover_langgraph=False) == RuntimeContext()


def _install_langgraph_config(
    monkeypatch: pytest.MonkeyPatch,
    get_config: Any,
) -> None:
    package = ModuleType("langgraph")
    config = ModuleType("langgraph.config")
    config.get_config = get_config  # type: ignore[attr-defined]
    package.config = config  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "langgraph", package)
    monkeypatch.setitem(sys.modules, "langgraph.config", config)
