"""Exercise projection, abstraction, epsilon, and lifecycle with real LangGraph."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph

from agentic_rv import Deployment
from agentic_rv.errors import OperationBlocked

from .monitor import latest_monitor

CONFIG = Path(__file__).with_name("deployment.yaml")
ACTOR_EMAIL = "researcher@example.org"
API_TOKEN = "demo-token-do-not-forward"
INTERNAL_NOTE = "internal-routing-note"


class AgentState(TypedDict):
    """State passed through the demonstration graph."""

    action: str
    actor_email: str
    api_token: str
    internal_note: str
    result: NotRequired[str]


def build_graph(execute_action: Callable[..., str]) -> Any:
    """Compile a one-node real LangGraph ``StateGraph``."""

    def agent_node(state: AgentState) -> dict[str, str]:
        return {
            "result": execute_action(
                action=state["action"],
                actor_email=state["actor_email"],
                api_token=state["api_token"],
                internal_note=state["internal_note"],
            )
        }

    builder = StateGraph(AgentState)
    builder.add_node("agent", agent_node)
    builder.add_edge(START, "agent")
    builder.add_edge("agent", END)
    return builder.compile()


def run_demo() -> dict[str, Any]:
    """Run a stateful allow/block prefix plus one epsilon event."""

    side_effects: list[str] = []

    def execute_action(
        *,
        action: str,
        actor_email: str,
        api_token: str,
        internal_note: str,
    ) -> str:
        assert actor_email == ACTOR_EMAIL
        assert api_token == API_TOKEN
        assert internal_note == INTERNAL_NOTE
        side_effects.append(action)
        return f"executed:{action}"

    with Deployment.load(CONFIG) as deployment:
        monitor = latest_monitor()
        asyncio.run(deployment.runtime.reset_monitors())

        adapter = deployment.langgraph
        assert adapter is not None
        guarded_action = adapter.guard_tool(execute_action, name="workflow_action")
        monitored_graph = adapter.wrap_graph(build_graph(guarded_action))

        def invoke(action: str) -> str:
            state = monitored_graph.invoke(
                {
                    "action": action,
                    "actor_email": ACTOR_EMAIL,
                    "api_token": API_TOKEN,
                    "internal_note": INTERNAL_NOTE,
                },
                config={"configurable": {"thread_id": f"pipeline-{action}"}},
            )
            return str(state["result"])

        blocked_message = ""
        try:
            invoke("export_records")
        except OperationBlocked as exc:
            blocked_message = str(exc)
        else:  # pragma: no cover - a failed safety assertion
            raise AssertionError("export_records unexpectedly ran before read_records")

        read_result = invoke("read_records")
        export_result = invoke("export_records")
        health_result = invoke("health_check")

        deployment.runtime.flush_sync()
        stats = dict(deployment.runtime.stats_sync())
        before_close = monitor.snapshot()

    after_close = monitor.snapshot()
    assert side_effects == ["read_records", "export_records", "health_check"]
    return {
        "blocked_message": blocked_message,
        "read_result": read_result,
        "export_result": export_result,
        "health_result": health_result,
        "side_effects": side_effects,
        "monitor_before_close": before_close,
        "monitor_after_close": after_close,
        "stats": stats,
    }


def main() -> None:
    result = run_demo()
    before_close = result["monitor_before_close"]
    after_close = result["monitor_after_close"]
    print("BLOCK: export_records before read_records -> blocked before execution")
    print(f"DETAIL: {result['blocked_message']}")
    print(f"ALLOW: read_records -> {result['read_result']}")
    print(f"ALLOW: export_records after read_records -> {result['export_result']}")
    print(f"EPSILON: health_check -> {result['health_result']} without monitor delivery")
    print(f"MONITOR REQUESTS: {before_close['requests_seen']}")
    print("SANITIZED OBSERVATIONS: " + json.dumps(before_close["observations"], sort_keys=True))
    print(f"LIFECYCLE: {json.dumps(after_close['lifecycle'], sort_keys=True)}")
    print(f"SIDE EFFECTS: {json.dumps(result['side_effects'])}")
    print(f"RUNTIME STATS: {json.dumps(result['stats'], sort_keys=True)}")


if __name__ == "__main__":
    main()
