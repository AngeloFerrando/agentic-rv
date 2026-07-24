"""Compare multi-monitor policy and failure modes on a real LangGraph graph."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph

from agentic_rv import Deployment
from agentic_rv.errors import OperationBlocked
from agentic_rv.trace import MemoryAuditWriter

from .monitor import advisory_snapshot, reset_advisories

EXAMPLE_DIR = Path(__file__).parent
SCENARIOS = {
    "priority": EXAMPLE_DIR / "deployment.yaml",
    "fail_closed": EXAMPLE_DIR / "fail_closed.yaml",
    "fail_open": EXAMPLE_DIR / "fail_open.yaml",
}
SYNCHRONOUS_MONITORS = frozenset(
    {
        "alpha-mandatory",
        "zeta-mandatory",
        "optional-review",
    }
)


class AgentState(TypedDict):
    """State passed through the demonstration graph."""

    action: str
    result: NotRequired[str]


def build_graph(execute_action: Callable[..., str]) -> Any:
    """Compile a one-node real LangGraph ``StateGraph``."""

    def agent_node(state: AgentState) -> dict[str, str]:
        return {"result": execute_action(action=state["action"])}

    builder = StateGraph(AgentState)
    builder.add_node("agent", agent_node)
    builder.add_edge(START, "agent")
    builder.add_edge("agent", END)
    return builder.compile()


def run_scenario(name: str, config_path: Path) -> dict[str, Any]:
    """Run one configuration and expose its online and post-hoc decisions."""

    reset_advisories()
    side_effects: list[str] = []
    audit = MemoryAuditWriter()

    def execute_action(*, action: str) -> str:
        side_effects.append(action)
        return f"executed:{action}"

    deployment = Deployment.load(config_path)
    deployment.runtime.audit_writer = audit

    blocked_message = ""
    graph_result: Mapping[str, Any] | None = None
    with deployment:
        adapter = deployment.langgraph
        assert adapter is not None
        guarded_action = adapter.guard_tool(execute_action, name="publish_report")
        graph = adapter.wrap_graph(build_graph(guarded_action))

        try:
            graph_result = graph.invoke(
                {"action": "publish_report"},
                config={"configurable": {"thread_id": f"policy-{name}"}},
            )
        except OperationBlocked as exc:
            blocked_message = str(exc)

        deployment.runtime.flush_sync()
        stats = dict(deployment.runtime.stats_sync())

    online_decisions = [
        decision
        for decision in audit.decisions
        if any(response.monitor_id in SYNCHRONOUS_MONITORS for response in decision.responses)
    ]
    if len(online_decisions) != 1:
        raise AssertionError(f"expected one monitored tool decision, got {len(online_decisions)}")
    online = online_decisions[0]

    return {
        "outcome": "blocked" if blocked_message else "executed",
        "graph_result": dict(graph_result) if graph_result is not None else None,
        "blocked_message": blocked_message,
        "side_effects": side_effects,
        "online_reaction": online.reaction.value,
        "online_reason": online.reason,
        "online_response_order": [response.monitor_id for response in online.responses],
        "online_statuses": {response.monitor_id: response.status.value for response in online.responses},
        "online_verdicts": {response.monitor_id: response.verdict.value for response in online.responses},
        "async_monitor_in_online_decision": any(
            response.monitor_id == "async-auditor" for response in online.responses
        ),
        "advisories": advisory_snapshot(),
        "stats": stats,
    }


def run_demo() -> dict[str, dict[str, Any]]:
    """Run every named scenario without changing the LangGraph application."""

    return {name: run_scenario(name, config_path) for name, config_path in SCENARIOS.items()}


def main() -> None:
    print(json.dumps(run_demo(), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
