"""Cross-adapter execution context and optional LangGraph scope discovery."""

from __future__ import annotations

import contextlib
import contextvars
import importlib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from agentic_rv.models import Correlation, JSONValue, Scope, to_jsonable


@dataclass(frozen=True, slots=True)
class RuntimeContext:
    """Causal context inherited by nested framework and protocol adapters."""

    scope: Scope = field(default_factory=Scope)
    correlation: Correlation = field(default_factory=Correlation)


_CONTEXT: contextvars.ContextVar[RuntimeContext | None] = contextvars.ContextVar(
    "agentic_rv_context",
    default=None,
)


@contextlib.contextmanager
def bind_context(context: RuntimeContext) -> Iterator[RuntimeContext]:
    """Bind causal context for nested adapter calls."""

    token = _CONTEXT.set(context)
    try:
        yield context
    finally:
        _CONTEXT.reset(token)


def current_context(*, discover_langgraph: bool = True) -> RuntimeContext:
    """Return explicit context or derive the active LangGraph node context."""

    explicit = _CONTEXT.get()
    if explicit is not None:
        return explicit
    if discover_langgraph:
        discovered = _discover_langgraph_context()
        if discovered is not None:
            return discovered
    return RuntimeContext()


def _discover_langgraph_context() -> RuntimeContext | None:
    try:
        config_module: Any = importlib.import_module("langgraph.config")
        config = config_module.get_config()
    except (ImportError, RuntimeError):
        return None

    configurable = _as_mapping(config.get("configurable"))
    metadata = _as_mapping(config.get("metadata"))
    node = _first(metadata, "langgraph_node", "node")
    checkpoint_ns = _first(configurable, "checkpoint_ns")
    task_id = _first(configurable, "__pregel_task_id", "task_id")
    thread_id = _first(configurable, "thread_id")
    step = _first(metadata, "langgraph_step")
    triggers = metadata.get("langgraph_triggers")

    path = tuple(part for part in str(checkpoint_ns or "").split("|") if part)
    protocol_ids: dict[str, JSONValue] = {}
    for key, value in (
        ("langgraph_task_id", task_id),
        ("langgraph_step", step),
        ("langgraph_triggers", triggers),
    ):
        if value is not None:
            protocol_ids[key] = to_jsonable(value)

    if not any((thread_id, checkpoint_ns, task_id, node, step, triggers)):
        return None
    return RuntimeContext(
        scope=Scope(
            trace_id=str(thread_id) if thread_id is not None else None,
            run_id=str(task_id) if task_id is not None else None,
            path=path,
            node=str(node) if node is not None else None,
            branch=str(task_id) if task_id is not None else None,
        ),
        correlation=Correlation(
            operation_id=str(task_id) if task_id is not None else None,
            protocol_ids=protocol_ids,
        ),
    )


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _first(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None
