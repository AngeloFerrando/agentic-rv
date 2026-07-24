"""Record a real LangGraph execution and replay its events offline."""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
import uuid
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph

from agentic_rv import Deployment
from agentic_rv.config import TraceSpec
from agentic_rv.trace import iter_trace_records, read_events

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


def run_demo(output_dir: Path | None = None) -> dict[str, Any]:
    """Record one live execution, then replay its canonical events once."""

    if output_dir is None:
        output_dir = Path(tempfile.mkdtemp(prefix="agentic-rv-trace-"))
    else:
        output_dir.mkdir(parents=True, exist_ok=True)
    trace_path = (output_dir / f"trace-{uuid.uuid4().hex}.jsonl").resolve()

    configured = Deployment.load(CONFIG)
    live_spec = replace(
        configured.spec,
        runtime=replace(
            configured.spec.runtime,
            trace=TraceSpec(
                enabled=True,
                path=str(trace_path),
                flush_each_record=True,
            ),
        ),
    )

    side_effects: list[str] = []

    def execute_action(*, action: str) -> str:
        side_effects.append(action)
        return f"executed:{action}"

    with Deployment.from_spec(live_spec) as live:
        adapter = live.langgraph
        assert adapter is not None
        guarded_action = adapter.guard_tool(execute_action, name="execute_action")
        graph = adapter.wrap_graph(build_graph(guarded_action))
        graph_result = graph.invoke(
            {"action": "read_records"},
            config={"configurable": {"thread_id": "trace-live"}},
        )
        live.runtime.flush_sync()

    events = read_events(trace_path)
    record_counts = Counter(str(record["record_type"]) for record in iter_trace_records(trace_path))

    replay_spec = replace(
        configured.spec,
        runtime=replace(configured.spec.runtime, trace=TraceSpec()),
    )

    async def replay() -> Any:
        async with Deployment.from_spec(replay_spec) as offline:
            return await offline.runtime.replay(events)

    replay_report = asyncio.run(replay())
    replay_responses = replay_report.responses

    return {
        "trace_path": str(trace_path),
        "graph_result": dict(graph_result),
        "side_effects": side_effects,
        "record_counts": dict(sorted(record_counts.items())),
        "events_recorded": len(events),
        "events_replayed": len(replay_report.events),
        "replay_responses": len(replay_responses),
        "replay_all_offline": all(
            response.diagnostics.get("offline") is True for response in replay_responses
        ),
        "replay_reset_counts": sorted(
            {int(response.diagnostics["reset_count"]) for response in replay_responses}
        ),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="directory for a unique trace file (default: a fresh temporary directory)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    arguments = _parser().parse_args(argv)
    print(json.dumps(run_demo(arguments.output_dir), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
