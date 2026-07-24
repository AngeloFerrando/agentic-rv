"""Run a real LangGraph tool call with a validated replacement."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph

from agentic_rv import Deployment

CONFIG = Path(__file__).with_name("deployment.yaml")


class TransferState(TypedDict):
    """Input and output state for the deterministic graph."""

    recipient: str
    amount: int
    receipt: NotRequired[str]


def build_graph(transfer: Callable[..., str]) -> Any:
    """Compile a one-node real ``StateGraph``."""

    def transfer_node(state: TransferState) -> dict[str, str]:
        return {
            "receipt": transfer(
                recipient=state["recipient"],
                amount=state["amount"],
            )
        }

    builder = StateGraph(TransferState)
    builder.add_node("transfer", transfer_node)
    builder.add_edge(START, "transfer")
    builder.add_edge("transfer", END)
    return builder.compile()


def run_demo() -> dict[str, Any]:
    """Run one original call and one monitor-proposed, validator-approved call."""

    executed: list[dict[str, Any]] = []

    def transfer(*, recipient: str, amount: int) -> str:
        executed.append({"recipient": recipient, "amount": amount})
        return f"sent:{amount}:to:{recipient}"

    with Deployment.load(CONFIG) as deployment:
        adapter = deployment.langgraph
        assert adapter is not None
        graph = adapter.wrap_graph(build_graph(adapter.guard_tool(transfer, name="transfer_funds")))

        ordinary = graph.invoke({"recipient": "alice", "amount": 40})
        capped = graph.invoke({"recipient": "bob", "amount": 250})
        deployment.runtime.flush_sync()

    assert executed == [
        {"recipient": "alice", "amount": 40},
        {"recipient": "bob", "amount": 100},
    ]
    return {
        "ordinary": dict(ordinary),
        "capped": dict(capped),
        "executed": executed,
    }


def main() -> None:
    result = run_demo()
    print(f"ALLOW: {result['ordinary']['receipt']}")
    print(f"REPLACE: requested 250, executed {result['capped']['receipt']}")
    print(f"EXECUTED CALLS: {json.dumps(result['executed'], sort_keys=True)}")


if __name__ == "__main__":
    main()
