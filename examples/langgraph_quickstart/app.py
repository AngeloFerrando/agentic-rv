"""Run a real LangGraph graph through Agentic-RV allow/block decisions."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph

from agentic_rv import Deployment
from agentic_rv.errors import OperationBlocked

CONFIG = Path(__file__).with_name("deployment.yaml")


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


def run_demo() -> dict[str, Any]:
    """Run one permitted input and one safely blocked input."""

    side_effects: list[str] = []

    def execute_action(*, action: str) -> str:
        side_effects.append(action)
        return f"executed:{action}"

    with Deployment.load(CONFIG) as deployment:
        adapter = deployment.langgraph
        assert adapter is not None

        guarded_action = adapter.guard_tool(execute_action, name="execute_action")
        compiled_graph = build_graph(guarded_action)
        monitored_graph = adapter.wrap_graph(compiled_graph)

        allowed = monitored_graph.invoke(
            {"action": "read_records"},
            config={"configurable": {"thread_id": "quickstart-allow"}},
        )

        blocked_message = ""
        try:
            monitored_graph.invoke(
                {"action": "delete_records"},
                config={"configurable": {"thread_id": "quickstart-block"}},
            )
        except OperationBlocked as exc:
            blocked_message = str(exc)
        else:  # pragma: no cover - a failed safety assertion
            raise AssertionError("delete_records unexpectedly reached the guarded function")

        deployment.runtime.flush_sync()
        stats = dict(deployment.runtime.stats_sync())

    assert side_effects == ["read_records"]
    return {
        "allowed": dict(allowed),
        "blocked_message": blocked_message,
        "side_effects": side_effects,
        "stats": stats,
    }


def main() -> None:
    result = run_demo()
    allowed = result["allowed"]
    assert isinstance(allowed, dict)
    print(f"ALLOW: read_records -> {allowed['result']}")
    print("BLOCK: delete_records -> blocked before execution")
    print(f"DETAIL: {result['blocked_message']}")
    print(f"SIDE EFFECTS: {json.dumps(result['side_effects'])}")
    print(f"RUNTIME STATS: {json.dumps(result['stats'], sort_keys=True)}")


if __name__ == "__main__":
    main()
