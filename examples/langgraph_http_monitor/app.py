"""Run a real LangGraph graph against a local HTTP monitor service."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph

from agentic_rv import Deployment
from agentic_rv.config import HTTPMonitorSpec
from agentic_rv.errors import OperationBlocked
from examples.langgraph_http_monitor.server import local_monitor_server

CONFIG = Path(__file__).with_name("deployment.yaml")


class AgentState(TypedDict):
    """State passed through the one-node example graph."""

    action: str
    result: NotRequired[str]


@dataclass(frozen=True, slots=True)
class DemoResult:
    """Stable summary proving what crossed each boundary."""

    allowed_result: str
    blocked_before_effect: bool
    side_effects: tuple[str, ...]
    monitor_requests: int
    decision_actions: tuple[str, ...]
    runtime_decisions: int
    server_stopped: bool


def build_graph(execute_action: Callable[..., str]) -> Any:
    """Compile a real LangGraph ``StateGraph`` using the guarded function."""

    def agent_node(state: AgentState) -> dict[str, str]:
        return {"result": execute_action(action=state["action"])}

    builder = StateGraph(AgentState)
    builder.add_node("agent", agent_node)
    builder.add_edge(START, "agent")
    builder.add_edge("agent", END)
    return builder.compile()


def run_demo(config_path: Path = CONFIG) -> DemoResult:
    """Run one allowed call and one call blocked by the HTTP service."""

    side_effects: list[str] = []

    def execute_action(*, action: str) -> str:
        side_effects.append(action)
        return f"executed:{action}"

    with local_monitor_server() as monitor_server:
        with _deployment_for_url(config_path, monitor_server.url) as deployment:
            adapter = deployment.langgraph
            if adapter is None:  # pragma: no cover - guarded by deployment validation
                raise RuntimeError("the LangGraph adapter must be enabled")

            guarded_action = adapter.guard_tool(execute_action, name="execute_action")
            monitored_graph = adapter.wrap_graph(build_graph(guarded_action))

            allowed = monitored_graph.invoke(
                {"action": "read_records"},
                config={"configurable": {"thread_id": "http-monitor-allow"}},
            )

            blocked = False
            try:
                monitored_graph.invoke(
                    {"action": "delete_records"},
                    config={"configurable": {"thread_id": "http-monitor-block"}},
                )
            except OperationBlocked:
                blocked = True

            deployment.runtime.flush_sync()
            runtime_decisions = deployment.runtime.stats_sync()["decisions"]

        captured = monitor_server.requests
        decision_actions = tuple(
            action
            for request in captured
            if request.get("decision") is True and (action := _request_action(request)) is not None
        )

    allowed_result = allowed.get("result")
    if not isinstance(allowed_result, str):  # pragma: no cover - example invariant
        raise RuntimeError("the graph did not return its expected result")
    return DemoResult(
        allowed_result=allowed_result,
        blocked_before_effect=blocked and "delete_records" not in side_effects,
        side_effects=tuple(side_effects),
        monitor_requests=len(captured),
        decision_actions=decision_actions,
        runtime_decisions=runtime_decisions,
        server_stopped=not monitor_server.is_running,
    )


def _deployment_for_url(config_path: Path, monitor_url: str) -> Deployment:
    """Use an ephemeral URL while retaining every setting from the YAML file."""

    template = Deployment.load(config_path)
    monitor = template.spec.monitors[0]
    implementation = monitor.implementation
    if not isinstance(implementation, HTTPMonitorSpec):
        raise TypeError("the first configured monitor must use the HTTP implementation")
    configured_monitor = replace(
        monitor,
        implementation=replace(implementation, url=monitor_url),
    )
    configured_spec = replace(
        template.spec,
        monitors=(configured_monitor, *template.spec.monitors[1:]),
    )
    return Deployment.from_spec(configured_spec)


def _request_action(request: Mapping[str, Any]) -> str | None:
    observation = request.get("observation")
    if not isinstance(observation, Mapping):
        return None
    payload = observation.get("payload")
    if not isinstance(payload, Mapping):
        return None
    call = payload.get("call")
    if not isinstance(call, Mapping):
        return None
    kwargs = call.get("kwargs")
    if not isinstance(kwargs, Mapping):
        return None
    action = kwargs.get("action")
    return action if isinstance(action, str) else None


def main() -> None:
    print(json.dumps(asdict(run_demo()), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
