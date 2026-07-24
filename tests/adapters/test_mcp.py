from __future__ import annotations

import asyncio
import importlib.util
from dataclasses import dataclass
from typing import Any

import pytest

from agentic_rv.adapters.mcp import MCPAdapter
from agentic_rv.context import RuntimeContext, bind_context, current_context
from agentic_rv.errors import OperationBlocked, ProtocolError
from agentic_rv.models import (
    Correlation,
    EventClassification,
    Reaction,
    Scope,
)

from .conftest import DecisionSpec, RecordingRuntime, payload


@dataclass
class InitializeResult:
    protocol_version: str = "2025-06-18"
    server_info: Any = None
    capabilities: Any = None
    instructions: str = "test server"


class FakeMCPSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.contexts: list[RuntimeContext] = []
        self.results: dict[str, Any] = {
            "initialize": InitializeResult(
                server_info={"name": "fake"},
                capabilities={"tools": {}},
            ),
            "call_tool": object(),
            "read_resource": object(),
        }
        self.errors: dict[str, BaseException] = {}
        self.entered: Any = None
        self.enter_calls = 0
        self.exit_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.exit_result: Any = False
        self.extra_attribute = object()

    async def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((method, args, kwargs))
        self.contexts.append(current_context(discover_langgraph=False))
        error = self.errors.get(method)
        if error is not None:
            raise error
        return self.results[method]

    async def initialize(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("initialize", *args, **kwargs)

    async def call_tool(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("call_tool", *args, **kwargs)

    async def read_resource(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("read_resource", *args, **kwargs)

    async def __aenter__(self) -> Any:
        self.enter_calls += 1
        return self if self.entered is None else self.entered

    async def __aexit__(self, *args: Any, **kwargs: Any) -> Any:
        self.exit_calls.append((args, kwargs))
        return self.exit_result


def _single_outcome(runtime: RecordingRuntime) -> dict[str, Any]:
    assert len(runtime.interventions) == 1
    return payload(runtime.interventions[0])


@pytest.mark.parametrize(
    ("method", "args", "kwargs", "kind"),
    [
        (
            "initialize",
            ("positional-init",),
            {"read_timeout_seconds": 3, "custom": object()},
            "mcp.initialize",
        ),
        (
            "call_tool",
            ("search", {"query": "rv"}),
            {"request_state": "request-17", "custom": object()},
            "mcp.tool.call",
        ),
        (
            "read_resource",
            ("file:///tmp/spec.txt",),
            {"meta": {"progressToken": "progress-4"}, "custom": object()},
            "mcp.resource.read",
        ),
    ],
)
async def test_interposing_allow_forwards_exact_shape_and_return_identity(
    method: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    kind: str,
) -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    session = FakeMCPSession()
    proxy = MCPAdapter(runtime).wrap_session(session)

    result = await getattr(proxy, method)(*args, **kwargs)

    assert result is session.results[method]
    assert len(session.calls) == 1
    forwarded_method, forwarded_args, forwarded_kwargs = session.calls[0]
    assert forwarded_method == method
    assert forwarded_args == args
    assert all(forwarded is original for forwarded, original in zip(forwarded_args, args, strict=True))
    assert forwarded_kwargs == kwargs
    assert all(forwarded_kwargs[key] is value for key, value in kwargs.items())
    before = runtime.decision_events[0]
    assert before.kind == kind
    assert before.phase == "before"
    assert before.classification is EventClassification.DECISION
    assert before.decision is not None
    expected_reactions = {Reaction.ALLOW, Reaction.LOG, Reaction.BLOCK}
    if method != "initialize":
        expected_reactions.add(Reaction.REPLACE)
    assert before.decision.supported_reactions == frozenset(expected_reactions)
    outcome = _single_outcome(runtime)
    assert outcome["reaction"] == "allow"
    assert outcome["success"] is True
    response = runtime.of_kind(kind)[-1]
    assert response.phase == "complete"
    assert response.correlation.parent_event_id == before.event_id
    assert response.correlation.operation_id == before.correlation.operation_id
    if method == "initialize":
        negotiated = runtime.of_kind("mcp.capabilities")
        assert len(negotiated) == 1
        assert payload(negotiated[0]) == {
            "protocol_version": "2025-06-18",
            "server_info": {"name": "fake"},
            "capabilities": {"tools": {}},
            "instructions": "test server",
        }


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("initialize", ()),
        ("call_tool", ("danger", {"command": "delete"})),
        ("read_resource", ("file:///secret",)),
    ],
)
async def test_block_never_invokes_wrapped_session(
    method: str,
    args: tuple[Any, ...],
) -> None:
    runtime = RecordingRuntime([Reaction.BLOCK])
    session = FakeMCPSession()
    proxy = MCPAdapter(runtime).wrap(session)

    with pytest.raises(OperationBlocked) as caught:
        await getattr(proxy, method)(*args)

    assert session.calls == []
    assert caught.value.event_id == runtime.decision_events[0].event_id
    outcome = _single_outcome(runtime)
    assert outcome["reaction"] == "block"
    assert outcome["details"]["wire_request_sent"] is False
    assert not any(event.phase == "complete" for event in runtime.of_kind(runtime.decision_events[0].kind))


@pytest.mark.parametrize(
    ("args", "kwargs", "replacement", "expected_args", "expected_kwargs"),
    [
        (
            ("old-tool", {"unsafe": True}),
            {"request_state": "one"},
            {"safe": True},
            ("old-tool", {"safe": True}),
            {"request_state": "one"},
        ),
        (
            ("old-tool", {"unsafe": True}),
            {},
            {"name": "safe-tool", "arguments": {"safe": True}},
            ("safe-tool", {"safe": True}),
            {},
        ),
        (
            (),
            {"name": "old", "arguments": {"unsafe": True}, "meta": {"x": 1}},
            {"name": "new", "arguments": {"safe": True}},
            (),
            {"name": "new", "arguments": {"safe": True}, "meta": {"x": 1}},
        ),
        (
            ("old", {"unsafe": True}),
            {"kept": 1},
            {"args": ["enveloped", {"safe": "yes"}], "kwargs": {"only": "new"}},
            ("enveloped", {"safe": "yes"}),
            {"only": "new"},
        ),
    ],
)
async def test_tool_replacement_forms_apply_once(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    replacement: Any,
    expected_args: tuple[Any, ...],
    expected_kwargs: dict[str, Any],
) -> None:
    runtime = RecordingRuntime([DecisionSpec(Reaction.REPLACE, replacement)])
    session = FakeMCPSession()
    proxy = MCPAdapter(runtime).wrap(session)

    result = await proxy.call_tool(*args, **kwargs)

    assert result is session.results["call_tool"]
    assert session.calls == [("call_tool", expected_args, expected_kwargs)]
    outcome = _single_outcome(runtime)
    assert outcome["reaction"] == "replace"
    assert outcome["details"]["replacement_applied"] is True


@pytest.mark.parametrize(
    ("args", "kwargs", "replacement", "expected_args", "expected_kwargs"),
    [
        (
            ("file:///unsafe",),
            {"meta": {"kept": True}},
            "file:///safe",
            ("file:///safe",),
            {"meta": {"kept": True}},
        ),
        (
            (),
            {"uri": "file:///unsafe", "custom": 4},
            {"uri": "file:///safe"},
            (),
            {"uri": "file:///safe", "custom": 4},
        ),
        (
            ("file:///unsafe",),
            {"discarded": True},
            {"args": ["file:///safe"], "kwargs": {"replaced": True}},
            ("file:///safe",),
            {"replaced": True},
        ),
    ],
)
async def test_resource_replacement_forms_apply_once(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    replacement: Any,
    expected_args: tuple[Any, ...],
    expected_kwargs: dict[str, Any],
) -> None:
    runtime = RecordingRuntime([DecisionSpec(Reaction.REPLACE, replacement)])
    session = FakeMCPSession()

    await MCPAdapter(runtime).wrap(session).read_resource(*args, **kwargs)

    assert session.calls == [("read_resource", expected_args, expected_kwargs)]
    assert _single_outcome(runtime)["reaction"] == "replace"


@pytest.mark.parametrize(
    ("method", "replacement", "match"),
    [
        ("call_tool", "not-a-mapping", "tool replacement"),
        ("read_resource", {"uri": 42}, "string URI"),
        ("initialize", {}, "does not support replacement"),
    ],
)
async def test_invalid_or_unavailable_replacement_fails_before_side_effect(
    method: str,
    replacement: Any,
    match: str,
) -> None:
    runtime = RecordingRuntime([DecisionSpec(Reaction.REPLACE, replacement)])
    session = FakeMCPSession()
    proxy = MCPAdapter(runtime).wrap(session)
    args = {
        "call_tool": ("tool", {"x": 1}),
        "read_resource": ("file:///x",),
        "initialize": (),
    }[method]

    with pytest.raises(ProtocolError, match=match):
        await getattr(proxy, method)(*args)

    assert session.calls == []
    outcome = _single_outcome(runtime)
    assert outcome["success"] is False
    assert outcome["details"]["wire_request_sent"] is False


@pytest.mark.parametrize(
    ("mode_kwargs", "method", "args"),
    [
        ({"interpose": False}, "call_tool", ("tool", {"x": 1})),
        ({"mode": "passive"}, "read_resource", ("file:///x",)),
        ({"mode": "observe"}, "initialize", ()),
    ],
)
async def test_passive_mode_observes_but_never_decides_or_claims_enforcement(
    mode_kwargs: dict[str, Any],
    method: str,
    args: tuple[Any, ...],
) -> None:
    runtime = RecordingRuntime([Reaction.BLOCK])
    session = FakeMCPSession()
    proxy = MCPAdapter(runtime, **mode_kwargs).wrap(session)

    result = await getattr(proxy, method)(*args, sentinel=object())

    assert result is session.results[method]
    assert len(session.calls) == 1
    assert runtime.decision_events == []
    assert runtime.interventions == []
    before = runtime.of_kind(
        {
            "call_tool": "mcp.tool.call",
            "read_resource": "mcp.resource.read",
            "initialize": "mcp.initialize",
        }[method]
    )[0]
    assert before.phase == "before"
    assert before.classification is EventClassification.OBSERVATION
    assert before.decision is None
    assert runtime.decision_specs == [DecisionSpec(Reaction.BLOCK)]


async def test_exception_is_preserved_and_error_event_is_correlated() -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    session = FakeMCPSession()
    expected = ConnectionError("transport down")
    session.errors["call_tool"] = expected

    with pytest.raises(ConnectionError) as caught:
        await MCPAdapter(runtime).wrap(session).call_tool("search", {})

    assert caught.value is expected
    assert len(session.calls) == 1
    before = runtime.decision_events[0]
    event = runtime.of_kind("mcp.tool.call")[-1]
    assert event.phase == "error"
    assert event.correlation.parent_event_id == before.event_id
    assert payload(event)["error"] == {
        "type": "ConnectionError",
        "message": "transport down",
    }
    assert len(runtime.interventions) == 1


async def test_protocol_error_result_is_returned_and_observed_as_error() -> None:
    runtime = RecordingRuntime([Reaction.LOG])
    session = FakeMCPSession()
    result = {"isError": True, "content": [{"text": "tool reported failure"}]}
    session.results["call_tool"] = result

    returned = await MCPAdapter(runtime).wrap(session).call_tool("failing", {})

    assert returned is result
    response = runtime.of_kind("mcp.tool.call")[-1]
    assert response.phase == "error"
    assert payload(response)["protocol_error"] is True
    assert payload(response)["response"] == result


async def test_cancellation_is_preserved_and_published() -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    session = FakeMCPSession()
    expected = asyncio.CancelledError()
    session.errors["read_resource"] = expected

    with pytest.raises(asyncio.CancelledError) as caught:
        await MCPAdapter(runtime).wrap(session).read_resource("file:///slow")

    assert caught.value is expected
    assert len(session.calls) == 1
    assert runtime.of_kind("mcp.resource.read")[-1].phase == "cancelled"


async def test_correlation_and_bound_context_propagate_to_wire_operation() -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    session = FakeMCPSession()
    outer = RuntimeContext(
        scope=Scope(trace_id="trace-1", node="planner"),
        correlation=Correlation(
            operation_id="outer-operation",
            protocol_ids={"tenant": "research"},
        ),
    )

    with bind_context(outer):
        await (
            MCPAdapter(runtime)
            .wrap(session)
            .call_tool(
                "search",
                {"q": "adapter"},
                request_state="request-99",
                meta={"progressToken": "progress-5"},
            )
        )

    before = runtime.decision_events[0]
    assert before.scope == outer.scope
    assert before.correlation.operation_id == "request-99"
    assert before.correlation.protocol_ids == {
        "tenant": "research",
        "mcp_method": "call_tool",
        "mcp_tool": "search",
        "mcp_request_state": "request-99",
        "mcp_progress_token": "progress-5",
    }
    wire_context = session.contexts[0]
    assert wire_context.scope == outer.scope
    assert wire_context.correlation.operation_id == "request-99"
    assert wire_context.correlation.parent_event_id == before.event_id
    assert before.event_id in wire_context.correlation.causal_event_ids


async def test_context_manager_and_delegated_attributes_forward_exactly() -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    outer = FakeMCPSession()
    entered = FakeMCPSession()
    entered.exit_result = object()
    outer.entered = entered
    proxy = MCPAdapter(runtime).wrap(outer)

    assert proxy.extra_attribute is outer.extra_attribute
    returned = await proxy.__aenter__()
    assert returned is proxy
    assert outer.enter_calls == 1
    assert proxy.__wrapped__ is entered
    await proxy.call_tool("inside-context", {})
    assert len(entered.calls) == 1
    assert outer.calls == []

    exc_type = RuntimeError
    exc = RuntimeError("body failed")
    traceback = object()
    marker = object()
    result = await proxy.__aexit__(exc_type, exc, traceback, marker=marker)

    assert result is entered.exit_result
    assert entered.exit_calls == [((exc_type, exc, traceback), {"marker": marker})]


async def test_unadvertised_reaction_fails_without_wire_request() -> None:
    runtime = RecordingRuntime([Reaction.ESCALATE])
    session = FakeMCPSession()

    with pytest.raises(ProtocolError, match="cannot apply reaction 'escalate'"):
        await MCPAdapter(runtime).wrap(session).call_tool("tool", {})

    assert session.calls == []
    outcome = _single_outcome(runtime)
    assert outcome["reaction"] == "escalate"
    assert outcome["success"] is False


@pytest.mark.skipif(
    importlib.util.find_spec("mcp") is None,
    reason="optional mcp SDK is not installed",
)
async def test_real_mcp_sdk_uri_and_metadata_values_forward_unchanged() -> None:
    from mcp.types import AnyUrl

    runtime = RecordingRuntime([Reaction.ALLOW])
    session = FakeMCPSession()
    uri = AnyUrl("file:///tmp/specification.txt")
    metadata = {"progressToken": 8}

    returned = (
        await MCPAdapter(runtime)
        .wrap(session)
        .read_resource(
            uri,
            meta=metadata,
        )
    )

    assert returned is session.results["read_resource"]
    assert session.calls[0][1][0] is uri
    assert session.calls[0][2]["meta"] is metadata
    assert runtime.decision_events[0].correlation.protocol_ids["mcp_resource_uri"] == str(uri)
