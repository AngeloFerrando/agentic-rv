from __future__ import annotations

import asyncio
import importlib.util
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from agentic_rv.adapters.langgraph import LangGraphAdapter
from agentic_rv.context import RuntimeContext, bind_context, current_context
from agentic_rv.errors import OperationBlocked, ProtocolError
from agentic_rv.models import (
    Correlation,
    EventClassification,
    Reaction,
    Scope,
)

from .conftest import DecisionSpec, RecordingRuntime, payload


class FakeGraph:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.contexts: list[RuntimeContext] = []
        self.result = object()
        self.error: BaseException | None = None
        self.history = ["checkpoint-1", "checkpoint-2"]
        self.extra_attribute = object()

    def _record(
        self,
        method: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        self.calls.append((method, args, kwargs))
        self.contexts.append(current_context(discover_langgraph=False))
        if self.error is not None:
            raise self.error
        return self.result

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("invoke", args, kwargs)

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("ainvoke", args, kwargs)

    def batch(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("batch", args, kwargs)

    async def abatch(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("abatch", args, kwargs)

    def stream(self, *args: Any, **kwargs: Any) -> Iterator[Any]:
        self._record("stream", args, kwargs)
        yield "first"
        yield "second"

    async def astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        self._record("astream", args, kwargs)
        yield "first"
        yield "second"

    def get_state(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("get_state", args, kwargs)

    async def aget_state(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("aget_state", args, kwargs)

    def update_state(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("update_state", args, kwargs)

    async def aupdate_state(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("aupdate_state", args, kwargs)

    def get_state_history(self, *args: Any, **kwargs: Any) -> Iterator[Any]:
        self._record("get_state_history", args, kwargs)
        yield from self.history

    async def aget_state_history(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        self._record("aget_state_history", args, kwargs)
        for item in self.history:
            yield item


def _intervention_payload(runtime: RecordingRuntime) -> dict[str, Any]:
    assert len(runtime.interventions) == 1
    return payload(runtime.interventions[0])


def test_callback_handler_is_passive_and_correlates_nested_runs() -> None:
    runtime = RecordingRuntime()
    adapter = LangGraphAdapter(runtime, adapter_id="lg-test")
    handler = adapter.handler
    metadata = {
        "langgraph_node": "planner",
        "langgraph_triggers": ["start:planner"],
        "configurable": {
            "thread_id": "thread-7",
            "checkpoint_ns": "root|planner",
            "__pregel_task_id": "branch-2",
        },
    }

    handler.on_chain_start(
        {"name": "parent"},
        {"question": "hello"},
        run_id="parent-run",
        metadata=metadata,
        tags=["test"],
    )
    parent_start = runtime.of_kind("langgraph.node")[0]
    handler.on_chain_start(
        {"name": "child"},
        {"draft": True},
        run_id="child-run",
        parent_run_id="parent-run",
        metadata={"checkpoint_ns": "root|child"},
    )
    handler.on_chain_end(
        {"answer": 42},
        run_id="child-run",
        parent_run_id="parent-run",
    )
    handler.on_chain_end({"done": True}, run_id="parent-run")

    assert runtime.decision_events == []
    assert runtime.interventions == []
    assert all(
        event.classification is EventClassification.OBSERVATION and event.decision is None
        for event in runtime.events
    )
    assert parent_start.source.adapter_id == "lg-test"
    assert parent_start.scope == Scope(
        trace_id="thread-7",
        run_id="parent-run",
        path=("root", "planner"),
        node="planner",
        branch="branch-2",
    )
    child_start = next(
        event for event in runtime.events if event.phase == "start" and event.scope.run_id == "child-run"
    )
    assert child_start.correlation.parent_event_id == parent_start.event_id
    child_end = next(
        event for event in runtime.events if event.phase == "complete" and event.scope.run_id == "child-run"
    )
    assert child_end.correlation.parent_event_id == child_start.event_id
    assert child_start.event_id in child_end.correlation.causal_event_ids
    assert runtime.of_kind("langgraph.route")[0].phase == "selected"
    assert runtime.of_kind("langgraph.checkpoint")[0].phase == "observed"


def test_callback_handler_covers_model_tool_stream_custom_and_errors() -> None:
    runtime = RecordingRuntime()
    handler = LangGraphAdapter(runtime).handler

    handler.on_llm_start({}, ["prompt"], run_id="model")
    handler.on_llm_new_token("A", run_id="model", chunk={"index": 0})
    handler.on_stream_event({"delta": "B"}, run_id="model")
    handler.on_llm_end({"text": "AB"}, run_id="model")
    handler.on_tool_start({"name": "search"}, "query", run_id="tool")
    handler.on_tool_error(ValueError("bad tool"), run_id="tool")
    handler.on_custom_event("checkpoint_saved", {"id": 1}, run_id="custom")
    handler.on_custom_event("branch_selected", {"next": "writer"}, run_id="custom")

    assert handler.raise_error is False
    assert handler.run_inline is True
    assert handler.ignore_llm is False
    assert handler.ignore_chain is False
    assert [event.phase for event in runtime.of_kind("langgraph.model")] == [
        "start",
        "complete",
    ]
    assert runtime.of_kind("langgraph.model.token")[0].phase == "stream"
    assert runtime.of_kind("langgraph.model.stream")[0].phase == "stream"
    tool_error = runtime.of_kind("langgraph.tool")[-1]
    assert tool_error.phase == "error"
    assert payload(tool_error)["error"] == {
        "type": "ValueError",
        "message": "bad tool",
    }
    assert runtime.of_kind("langgraph.checkpoint")
    assert runtime.of_kind("langgraph.route")
    assert runtime.decision_events == []
    assert runtime.interventions == []


def test_callback_handler_covers_remaining_official_callback_surface() -> None:
    runtime = RecordingRuntime()
    adapter = LangGraphAdapter(runtime)
    handler = adapter.callback_handler()

    assert handler is adapter.handler
    assert handler.ignore_retry is False
    assert handler.ignore_agent is False
    assert handler.ignore_retriever is False
    assert handler.ignore_chat_model is False
    assert handler.ignore_custom_event is False
    handler.on_chat_model_start({}, [["hello"]], run_id="chat")
    handler.on_llm_error(RuntimeError("model failed"), run_id="chat")
    handler.on_tool_start({}, "input", run_id="tool-success")
    handler.on_tool_end("output", run_id="tool-success")
    handler.on_retriever_start({}, "query", run_id="retriever-success")
    handler.on_retriever_end(["document"], run_id="retriever-success")
    handler.on_retriever_start({}, "query", run_id="retriever-error")
    handler.on_retriever_error(
        LookupError("retrieval failed"),
        run_id="retriever-error",
    )
    handler.on_agent_action({"tool": "search"}, run_id="agent")
    handler.on_agent_finish({"return": "done"}, run_id="agent")
    handler.on_text("visible", run_id="text")
    handler.on_retry({"attempt": 2}, run_id="retry")
    handler.on_custom_event("interrupt_requested", {}, run_id="interrupt")
    handler.on_custom_event("state_changed", {}, run_id="state")
    handler.on_custom_event("domain_signal", {}, run_id="custom")
    handler.on_chain_start({}, {}, run_id="chain-error")
    handler.on_chain_error(ValueError("chain failed"), run_id="chain-error")

    assert runtime.of_kind("langgraph.model")[-1].phase == "error"
    assert runtime.of_kind("langgraph.tool")[-1].phase == "complete"
    assert [event.phase for event in runtime.of_kind("langgraph.retriever")] == [
        "start",
        "complete",
        "start",
        "error",
    ]
    assert runtime.of_kind("langgraph.agent.action")
    assert runtime.of_kind("langgraph.agent")
    assert runtime.of_kind("langgraph.text")
    assert runtime.of_kind("langgraph.retry")
    assert runtime.of_kind("langgraph.interrupt")
    assert runtime.of_kind("langgraph.state")
    assert runtime.of_kind("langgraph.custom")
    assert runtime.of_kind("langgraph.run")[-1].phase == "error"
    assert runtime.decision_events == []
    assert runtime.interventions == []


@pytest.mark.parametrize("method_name", ["invoke", "batch"])
def test_graph_proxy_sync_allow_forwards_exactly_once_and_copies_config(
    method_name: str,
) -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    graph = FakeGraph()
    proxy = LangGraphAdapter(runtime).wrap_graph(graph)
    existing_callback = object()
    original_config = {
        "callbacks": [existing_callback],
        "configurable": {"thread_id": "thread"},
    }
    outer_context = RuntimeContext(
        scope=Scope(trace_id="outer"),
        correlation=Correlation(operation_id="outer-operation"),
    )

    with bind_context(outer_context):
        result = getattr(proxy, method_name)(
            {"input": 1},
            config=original_config,
            marker=object(),
        )

    assert result is graph.result
    assert len(graph.calls) == 1
    called_method, args, kwargs = graph.calls[0]
    assert called_method == method_name
    assert args == ({"input": 1},)
    forwarded_config = kwargs["config"]
    assert forwarded_config is not original_config
    assert forwarded_config["configurable"] is original_config["configurable"]
    assert forwarded_config["callbacks"][0] is existing_callback
    assert forwarded_config["callbacks"][1] is proxy.adapter.handler
    assert original_config["callbacks"] == [existing_callback]
    assert graph.contexts[0].scope.trace_id == "outer"
    before = runtime.decision_events[0]
    assert graph.contexts[0].correlation.parent_event_id == before.event_id
    assert before.decision is not None
    assert before.decision.supported_reactions == frozenset(
        {Reaction.ALLOW, Reaction.LOG, Reaction.BLOCK, Reaction.REPLACE}
    )
    outcome = _intervention_payload(runtime)
    assert outcome["reaction"] == "allow"
    assert outcome["success"] is True
    complete = runtime.of_kind("langgraph.run")[-1]
    assert complete.phase == "complete"
    assert complete.correlation.parent_event_id == before.event_id


def test_graph_proxy_sync_block_never_invokes_graph() -> None:
    runtime = RecordingRuntime([Reaction.BLOCK])
    graph = FakeGraph()
    proxy = LangGraphAdapter(runtime).wrap(graph)

    with pytest.raises(OperationBlocked) as caught:
        proxy.invoke({"unsafe": True})

    assert graph.calls == []
    assert caught.value.event_id == runtime.decision_events[0].event_id
    outcome = _intervention_payload(runtime)
    assert outcome["reaction"] == "block"
    assert outcome["details"]["operation_invoked"] is False


def test_graph_proxy_sync_replace_changes_only_input_and_invokes_once() -> None:
    runtime = RecordingRuntime([DecisionSpec(Reaction.REPLACE, {"input": {"safe": True}})])
    graph = FakeGraph()
    proxy = LangGraphAdapter(runtime).wrap(graph)
    config = {"metadata": {"tenant": "one"}}

    result = proxy.invoke({"unsafe": True}, config=config, flag="kept")

    assert result is graph.result
    assert len(graph.calls) == 1
    _, args, kwargs = graph.calls[0]
    assert args == ({"safe": True},)
    assert kwargs["flag"] == "kept"
    assert kwargs["config"]["metadata"] == {"tenant": "one"}
    assert kwargs["config"]["callbacks"] == [proxy.adapter.handler]
    outcome = _intervention_payload(runtime)
    assert outcome["reaction"] == "replace"
    assert outcome["details"]["replacement_applied"] is True


@pytest.mark.parametrize(
    ("reaction", "replacement", "expected_input", "blocked"),
    [
        (Reaction.ALLOW, None, {"raw": 1}, False),
        (Reaction.LOG, None, {"raw": 1}, False),
        (Reaction.REPLACE, {"request": "safe"}, {"request": "safe"}, False),
        (Reaction.BLOCK, None, None, True),
    ],
)
async def test_graph_proxy_async_allow_log_replace_and_block(
    reaction: Reaction,
    replacement: Any,
    expected_input: Any,
    blocked: bool,
) -> None:
    runtime = RecordingRuntime([DecisionSpec(reaction, replacement)])
    graph = FakeGraph()
    proxy = LangGraphAdapter(runtime).wrap_graph(graph)

    if blocked:
        with pytest.raises(OperationBlocked):
            await proxy.ainvoke({"raw": 1})
        assert graph.calls == []
    else:
        assert await proxy.ainvoke({"raw": 1}) is graph.result
        assert len(graph.calls) == 1
        assert graph.calls[0][1][0] == expected_input

    outcome = _intervention_payload(runtime)
    assert outcome["reaction"] == reaction.value
    assert outcome["success"] is True


def test_graph_proxy_sync_stream_is_lazy_but_block_is_side_effect_free() -> None:
    allowed_runtime = RecordingRuntime([Reaction.ALLOW])
    allowed_graph = FakeGraph()
    stream = LangGraphAdapter(allowed_runtime).wrap(allowed_graph).stream({"x": 1})

    assert allowed_graph.calls == []
    assert list(stream) == ["first", "second"]
    assert len(allowed_graph.calls) == 1
    assert allowed_runtime.of_kind("langgraph.run")[-1].phase == "complete"

    blocked_runtime = RecordingRuntime([Reaction.BLOCK])
    blocked_graph = FakeGraph()
    with pytest.raises(OperationBlocked):
        LangGraphAdapter(blocked_runtime).wrap(blocked_graph).stream({"x": 1})
    assert blocked_graph.calls == []


async def test_graph_proxy_async_stream_replace_and_complete() -> None:
    runtime = RecordingRuntime([DecisionSpec(Reaction.REPLACE, {"input": {"safe": "stream"}})])
    graph = FakeGraph()
    proxy = LangGraphAdapter(runtime).wrap(graph)

    assert [item async for item in proxy.astream({"unsafe": True})] == [
        "first",
        "second",
    ]
    assert len(graph.calls) == 1
    assert graph.calls[0][1][0] == {"safe": "stream"}
    assert runtime.interventions
    assert runtime.of_kind("langgraph.run")[-1].phase == "complete"


def test_graph_proxy_observation_state_methods_do_not_claim_enforcement() -> None:
    runtime = RecordingRuntime()
    graph = FakeGraph()
    proxy = LangGraphAdapter(runtime).wrap(graph)

    assert proxy.get_state({"thread": "one"}) is graph.result

    assert len(graph.calls) == 1
    assert runtime.decision_events == []
    assert runtime.interventions == []
    state_events = runtime.of_kind("langgraph.state")
    assert [event.phase for event in state_events] == ["start", "complete"]
    assert all(event.classification is EventClassification.OBSERVATION for event in state_events)


async def test_graph_proxy_async_observation_state_is_passive() -> None:
    runtime = RecordingRuntime([Reaction.BLOCK])
    graph = FakeGraph()
    proxy = LangGraphAdapter(runtime).wrap(graph)

    assert await proxy.aget_state({"thread": "one"}) is graph.result

    assert [call[0] for call in graph.calls] == ["aget_state"]
    assert runtime.decision_events == []
    assert runtime.interventions == []
    assert [event.phase for event in runtime.of_kind("langgraph.state")] == [
        "start",
        "complete",
    ]
    assert runtime.decision_specs == [DecisionSpec(Reaction.BLOCK)]


def test_graph_proxy_update_state_replaces_values_not_config() -> None:
    runtime = RecordingRuntime([DecisionSpec(Reaction.REPLACE, {"values": {"safe": True}})])
    graph = FakeGraph()
    proxy = LangGraphAdapter(runtime).wrap(graph)
    config = {"configurable": {"thread_id": "thread"}}

    assert proxy.update_state(config, {"unsafe": True}, as_node="planner") is graph.result

    assert graph.calls == [
        (
            "update_state",
            (config, {"safe": True}),
            {"as_node": "planner"},
        )
    ]
    assert _intervention_payload(runtime)["reaction"] == "replace"
    assert runtime.of_kind("langgraph.state")[-1].phase == "complete"


async def test_graph_proxy_async_update_state_supports_call_envelope() -> None:
    replacement = {
        "args": [{"thread": "new"}, {"safe": True}],
        "kwargs": {"as_node": "replacement"},
    }
    runtime = RecordingRuntime([DecisionSpec(Reaction.REPLACE, replacement)])
    graph = FakeGraph()

    assert (
        await LangGraphAdapter(runtime)
        .wrap(graph)
        .aupdate_state(
            {"thread": "old"},
            {"unsafe": True},
        )
        is graph.result
    )

    assert graph.calls == [
        (
            "aupdate_state",
            ({"thread": "new"}, {"safe": True}),
            {"as_node": "replacement"},
        )
    ]
    assert _intervention_payload(runtime)["reaction"] == "replace"


def test_graph_proxy_state_history_preserves_items_and_observes_checkpoints() -> None:
    runtime = RecordingRuntime()
    graph = FakeGraph()
    proxy = LangGraphAdapter(runtime).wrap(graph)

    assert list(proxy.get_state_history({"thread": "one"})) == graph.history

    assert [call[0] for call in graph.calls] == ["get_state_history"]
    events = runtime.of_kind("langgraph.checkpoint")
    assert [event.phase for event in events] == [
        "start",
        "observed",
        "observed",
        "complete",
    ]
    assert [payload(event)["checkpoint"] for event in events[1:3]] == graph.history
    assert runtime.decision_events == []
    assert runtime.interventions == []


async def test_graph_proxy_async_state_history_preserves_items_and_events() -> None:
    runtime = RecordingRuntime()
    graph = FakeGraph()
    proxy = LangGraphAdapter(runtime).wrap(graph)

    assert [item async for item in proxy.aget_state_history("config")] == graph.history

    assert [call[0] for call in graph.calls] == ["aget_state_history"]
    assert [event.phase for event in runtime.of_kind("langgraph.checkpoint")] == [
        "start",
        "observed",
        "observed",
        "complete",
    ]


@pytest.mark.parametrize(
    ("method", "asynchronous", "cancelled"),
    [
        ("invoke", False, False),
        ("stream", False, False),
        ("ainvoke", True, False),
        ("astream", True, False),
        ("ainvoke", True, True),
    ],
)
async def test_graph_proxy_preserves_failures_and_records_terminal_phase(
    method: str,
    asynchronous: bool,
    cancelled: bool,
) -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    graph = FakeGraph()
    expected: BaseException = asyncio.CancelledError() if cancelled else RuntimeError("graph failed")
    graph.error = expected
    proxy = LangGraphAdapter(runtime).wrap(graph)

    error_type = asyncio.CancelledError if cancelled else RuntimeError
    with pytest.raises(error_type) as caught:
        if method == "invoke":
            proxy.invoke({"x": 1})
        elif method == "stream":
            list(proxy.stream({"x": 1}))
        elif method == "ainvoke":
            await proxy.ainvoke({"x": 1})
        elif method == "astream":
            _ = [item async for item in proxy.astream({"x": 1})]

    assert caught.value is expected
    assert len(graph.calls) == 1
    terminal = runtime.of_kind("langgraph.run")[-1]
    assert terminal.phase == ("cancelled" if cancelled else "error")
    assert len(runtime.interventions) == 1


def test_graph_proxy_delegates_unknown_attributes() -> None:
    graph = FakeGraph()
    proxy = LangGraphAdapter(RecordingRuntime()).wrap(graph)

    assert proxy.extra_attribute is graph.extra_attribute


@pytest.mark.parametrize(
    ("config", "match"),
    [
        ("invalid", "config must be a mapping"),
        ({"callbacks": object()}, "callbacks must be"),
    ],
)
def test_graph_proxy_rejects_invalid_callback_config_before_graph_call(
    config: Any,
    match: str,
) -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    graph = FakeGraph()

    with pytest.raises(ProtocolError, match=match):
        LangGraphAdapter(runtime).wrap(graph).invoke({"x": 1}, config=config)

    assert graph.calls == []
    assert len(runtime.interventions) == 1


def test_graph_proxy_does_not_duplicate_existing_adapter_callback() -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    graph = FakeGraph()
    adapter = LangGraphAdapter(runtime)
    config = {"callbacks": [adapter.handler]}

    adapter.wrap(graph).invoke({"x": 1}, config=config)

    forwarded = graph.calls[0][2]["config"]
    assert forwarded is not config
    assert forwarded["callbacks"] == [adapter.handler]
    assert config["callbacks"] == [adapter.handler]


@pytest.mark.parametrize(
    ("reaction", "replacement", "expected_args", "expected_kwargs", "blocked"),
    [
        (Reaction.ALLOW, None, (2,), {"scale": 3}, False),
        (Reaction.LOG, None, (2,), {"scale": 3}, False),
        (
            Reaction.REPLACE,
            {"args": [5], "kwargs": {"scale": 4}},
            (5,),
            {"scale": 4},
            False,
        ),
        (Reaction.REPLACE, {"scale": 10}, (2,), {"scale": 10}, False),
        (Reaction.BLOCK, None, (), {}, True),
    ],
)
def test_sync_tool_guard_enforces_each_supported_reaction_once(
    reaction: Reaction,
    replacement: Any,
    expected_args: tuple[Any, ...],
    expected_kwargs: dict[str, Any],
    blocked: bool,
) -> None:
    runtime = RecordingRuntime([DecisionSpec(reaction, replacement)])
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def tool(*args: Any, **kwargs: Any) -> int:
        calls.append((args, kwargs))
        return int(args[0]) * int(kwargs["scale"])

    guarded = LangGraphAdapter(runtime).guard_tool(tool, name="multiplier")
    if blocked:
        with pytest.raises(OperationBlocked):
            guarded(2, scale=3)
        assert calls == []
    else:
        result = guarded(2, scale=3)
        assert calls == [(expected_args, expected_kwargs)]
        assert result == expected_args[0] * expected_kwargs["scale"]

    outcome = _intervention_payload(runtime)
    assert outcome["reaction"] == reaction.value


@pytest.mark.parametrize(
    ("reaction", "replacement", "expected_args", "expected_kwargs", "blocked"),
    [
        (Reaction.ALLOW, None, (2,), {"scale": 3}, False),
        (
            Reaction.REPLACE,
            {"args": [7], "kwargs": {"scale": 2}},
            (7,),
            {"scale": 2},
            False,
        ),
        (Reaction.BLOCK, None, (), {}, True),
    ],
)
async def test_async_tool_guard_enforces_each_reaction_once(
    reaction: Reaction,
    replacement: Any,
    expected_args: tuple[Any, ...],
    expected_kwargs: dict[str, Any],
    blocked: bool,
) -> None:
    runtime = RecordingRuntime([DecisionSpec(reaction, replacement)])
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def tool(*args: Any, **kwargs: Any) -> int:
        calls.append((args, kwargs))
        return int(args[0]) * int(kwargs["scale"])

    guarded = LangGraphAdapter(runtime).guard_tool(tool)
    if blocked:
        with pytest.raises(OperationBlocked):
            await guarded(2, scale=3)
        assert calls == []
    else:
        assert await guarded(2, scale=3) == expected_args[0] * expected_kwargs["scale"]
        assert calls == [(expected_args, expected_kwargs)]

    assert _intervention_payload(runtime)["reaction"] == reaction.value


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_tool_guard_preserves_failure_and_emits_error(asynchronous: bool) -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    expected = LookupError("tool failed")

    if asynchronous:

        async def tool() -> None:
            raise expected

        guarded = LangGraphAdapter(runtime).guard_tool(tool)
        with pytest.raises(LookupError) as caught:
            await guarded()
    else:

        def tool() -> None:
            raise expected

        guarded = LangGraphAdapter(runtime).guard_tool(tool)
        with pytest.raises(LookupError) as caught:
            guarded()

    assert caught.value is expected
    assert len(runtime.interventions) == 1
    error_event = runtime.of_kind("langgraph.tool")[-1]
    assert error_event.phase == "error"
    assert payload(error_event)["error"] == {
        "type": "LookupError",
        "message": "tool failed",
    }


async def test_async_tool_guard_preserves_cancellation() -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    expected = asyncio.CancelledError()

    async def tool() -> None:
        raise expected

    with pytest.raises(asyncio.CancelledError) as caught:
        await LangGraphAdapter(runtime).guard_tool(tool)()

    assert caught.value is expected
    assert runtime.of_kind("langgraph.tool")[-1].phase == "cancelled"
    assert len(runtime.interventions) == 1


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_tool_guard_invalid_replacement_is_failed_intervention(
    asynchronous: bool,
) -> None:
    runtime = RecordingRuntime([DecisionSpec(Reaction.REPLACE, "not-a-call-replacement")])
    calls = 0
    if asynchronous:

        async def tool() -> None:
            nonlocal calls
            calls += 1

        guarded = LangGraphAdapter(runtime).guard_tool(tool)
        with pytest.raises(ProtocolError, match="native-tool replacement"):
            await guarded()
    else:

        def tool() -> None:
            nonlocal calls
            calls += 1

        guarded = LangGraphAdapter(runtime).guard_tool(tool)
        with pytest.raises(ProtocolError, match="native-tool replacement"):
            guarded()

    assert calls == 0
    outcome = _intervention_payload(runtime)
    assert outcome["reaction"] == "replace"
    assert outcome["success"] is False
    assert outcome["details"]["operation_invoked"] is False


async def test_async_boundary_rejects_unadvertised_reaction_without_side_effect() -> None:
    runtime = RecordingRuntime([Reaction.ABORT])
    graph = FakeGraph()

    with pytest.raises(ProtocolError, match="cannot apply reaction 'abort'"):
        await LangGraphAdapter(runtime).wrap(graph).ainvoke({"x": 1})

    assert graph.calls == []
    outcome = _intervention_payload(runtime)
    assert outcome["success"] is False
    assert outcome["reaction"] == "abort"


def test_sync_boundary_rejects_unadvertised_reaction_without_side_effect() -> None:
    runtime = RecordingRuntime([Reaction.PAUSE])
    graph = FakeGraph()

    with pytest.raises(ProtocolError, match="cannot apply reaction 'pause'"):
        LangGraphAdapter(runtime).wrap(graph).invoke({"x": 1})

    assert graph.calls == []
    outcome = _intervention_payload(runtime)
    assert outcome["success"] is False
    assert outcome["reaction"] == "pause"


@pytest.mark.skipif(
    importlib.util.find_spec("langgraph") is None,
    reason="optional langgraph SDK is not installed",
)
def test_real_langgraph_compiled_graph_accepts_proxy_and_callback() -> None:
    from langgraph.graph import END, START, StateGraph

    runtime = RecordingRuntime([Reaction.ALLOW])
    builder = StateGraph(dict)
    builder.add_node("increment", lambda state: {"count": state["count"] + 1})
    builder.add_edge(START, "increment")
    builder.add_edge("increment", END)
    compiled = builder.compile()

    result = (
        LangGraphAdapter(runtime)
        .wrap(compiled)
        .invoke(
            {"count": 1},
            config={"configurable": {"thread_id": "real-sdk-test"}},
        )
    )

    assert result == {"count": 2}
    assert len(runtime.decision_events) == 1
    assert runtime.interventions
    assert any(event.metadata.get("callback") is True for event in runtime.events)
