"""Benchmark condition catalogue.

The catalogue contains descriptive data only.  Optional SDK imports occur
inside worker factories, after the coordinator has spawned a fresh process.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class Condition:
    """One independently executable experimental condition."""

    name: str
    category: str
    baseline: str | None
    parameters: dict[str, Any]
    optional_dependency: str | None = None
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _core_conditions() -> list[Condition]:
    conditions = [
        Condition(
            name="direct.callable",
            category="direct",
            baseline=None,
            parameters={"kind": "direct"},
            description="A direct Python callable with no Agentic-RV instrumentation.",
        )
    ]
    for count in (0, 1, 2, 4, 8):
        conditions.append(
            Condition(
                name=f"langgraph.tool.m{count}",
                category="monitor_scaling",
                baseline="direct.callable",
                parameters={
                    "kind": "guarded_tool",
                    "monitor_count": count,
                    "verdict": "permit",
                },
                description=(f"A LangGraph native-tool guard with {count} immediate held monitor(s)."),
            )
        )

    for size in (0, 1_024, 16_384, 262_144):
        miss_name = f"payload.miss.{size}b"
        conditions.append(
            Condition(
                name=miss_name,
                category="payload_projection",
                baseline=None,
                parameters={
                    "kind": "payload",
                    "payload_bytes": size,
                    "projection": "miss",
                },
                description="Payload construction and decision path with no matching subscription.",
            )
        )
        for projection in ("header", "full", "hash"):
            conditions.append(
                Condition(
                    name=f"payload.{projection}.{size}b",
                    category="payload_projection",
                    baseline=miss_name,
                    parameters={
                        "kind": "payload",
                        "payload_bytes": size,
                        "projection": projection,
                    },
                    description=f"{projection} projection over a {size}-byte JSON string.",
                )
            )

    for mode in ("off", "buffered", "flush"):
        conditions.append(
            Condition(
                name=f"trace.{mode}",
                category="trace",
                baseline=None if mode == "off" else "trace.off",
                parameters={"kind": "trace", "trace_mode": mode},
                description=(
                    "No trace sink."
                    if mode == "off"
                    else (
                        "JSONL with per-record userspace flush."
                        if mode == "flush"
                        else "Buffered JSONL trace."
                    )
                ),
            )
        )

    for verdict in ("allow", "block"):
        conditions.append(
            Condition(
                name=f"intervention.{verdict}",
                category="intervention",
                baseline=None if verdict == "allow" else "intervention.allow",
                parameters={
                    "kind": "guarded_tool",
                    "monitor_count": 1,
                    "verdict": "permit" if verdict == "allow" else "reject",
                },
                description=(
                    "Permitted guarded side effect."
                    if verdict == "allow"
                    else "Rejected guarded side effect, caught before tool execution."
                ),
            )
        )
    return conditions


def _langgraph_conditions() -> list[Condition]:
    return [
        Condition(
            name="langgraph.graph.native",
            category="langgraph_graph",
            baseline=None,
            parameters={"kind": "langgraph_graph", "proxy": False, "monitor_count": 0},
            optional_dependency="langgraph",
            description="Native one-node compiled StateGraph invocation.",
        ),
        Condition(
            name="langgraph.graph.proxy0",
            category="langgraph_graph",
            baseline="langgraph.graph.native",
            parameters={"kind": "langgraph_graph", "proxy": True, "monitor_count": 0},
            optional_dependency="langgraph",
            description="Agentic-RV graph proxy with no registered monitor.",
        ),
        Condition(
            name="langgraph.graph.proxy1",
            category="langgraph_graph",
            baseline="langgraph.graph.native",
            parameters={"kind": "langgraph_graph", "proxy": True, "monitor_count": 1},
            optional_dependency="langgraph",
            description="Agentic-RV graph proxy with one immediate held monitor.",
        ),
    ]


def _reelay_conditions() -> list[Condition]:
    return [
        Condition(
            name="reelay.direct",
            category="reelay",
            baseline=None,
            parameters={
                "kind": "reelay_direct",
                "required_version": "25.0.0",
            },
            optional_dependency="reelay",
            description="Direct update of the externally installed fixed Reelay monitor.",
        ),
        Condition(
            name="reelay.agentic_rv",
            category="reelay",
            baseline="reelay.direct",
            parameters={
                "kind": "reelay_agentic_rv",
                "required_version": "25.0.0",
            },
            optional_dependency="reelay",
            description=("The same fixed Reelay monitor and valuation behind a held Agentic-RV decision."),
        ),
    ]


def all_conditions() -> tuple[Condition, ...]:
    """Return the stable full catalogue, including unavailable optional cells."""

    return tuple((*_core_conditions(), *_langgraph_conditions(), *_reelay_conditions()))


def dependency_available(module_name: str) -> bool:
    """Return whether an optional dependency can be imported."""

    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, AttributeError, ValueError):
        return False


def condition_available(condition: Condition) -> bool:
    dependency = condition.optional_dependency
    if dependency is None:
        return True
    if not dependency_available(dependency):
        return False
    if dependency == "reelay":
        try:
            installed = importlib.metadata.version("reelay")
        except importlib.metadata.PackageNotFoundError:
            return False
        return installed == str(condition.parameters["required_version"])
    return True


def available_conditions() -> tuple[Condition, ...]:
    return tuple(item for item in all_conditions() if condition_available(item))


def unavailable_conditions() -> tuple[Condition, ...]:
    return tuple(item for item in all_conditions() if not condition_available(item))


def get_condition(name: str, *, available_only: bool = True) -> Condition:
    source = available_conditions() if available_only else all_conditions()
    for condition in source:
        if condition.name == name:
            return condition
    known = ", ".join(item.name for item in source)
    raise KeyError(f"unknown or unavailable condition {name!r}; choices: {known}")
