from __future__ import annotations

import asyncio
import importlib.util
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from agentic_rv.adapters.a2a import A2AAdapter
from agentic_rv.context import RuntimeContext, bind_context, current_context
from agentic_rv.errors import OperationBlocked, ProtocolError
from agentic_rv.models import (
    Correlation,
    EventClassification,
    Reaction,
    Scope,
)

from .conftest import DecisionSpec, RecordingRuntime, payload


class FakeA2AClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.contexts: list[RuntimeContext] = []
        self.results: dict[str, Any] = {
            "get_agent_card": object(),
            "resolve_agent_card": object(),
            "get_card": object(),
            "get_extended_agent_card": object(),
            "send_message": object(),
            "send_task": object(),
            "get_task": object(),
            "list_tasks": object(),
            "get_task_status": object(),
            "cancel_task": object(),
        }
        self.stream_results: dict[str, list[Any]] = {
            "send_message_streaming": [],
            "send_streaming_message": [],
            "send_task_streaming": [],
            "subscribe": [],
            "resubscribe": [],
        }
        self.errors: dict[str, BaseException] = {}
        self.entered: Any = None
        self.enter_calls = 0
        self.exit_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.exit_result: Any = False
        self.close_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.close_result: Any = None
        self.extra_attribute = object()
        self._interceptors: list[Any] = []

    async def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((method, args, kwargs))
        self.contexts.append(current_context(discover_langgraph=False))
        error = self.errors.get(method)
        if error is not None:
            raise error
        return self.results[method]

    async def _stream(
        self,
        method: str,
        *args: Any,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        self.calls.append((method, args, kwargs))
        self.contexts.append(current_context(discover_langgraph=False))
        error = self.errors.get(method)
        if error is not None:
            raise error
        for item in self.stream_results[method]:
            yield item

    async def get_agent_card(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("get_agent_card", *args, **kwargs)

    async def resolve_agent_card(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("resolve_agent_card", *args, **kwargs)

    async def get_card(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("get_card", *args, **kwargs)

    async def get_extended_agent_card(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("get_extended_agent_card", *args, **kwargs)

    async def send_message(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("send_message", *args, **kwargs)

    async def send_message_streaming(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        async for item in self._stream("send_message_streaming", *args, **kwargs):
            yield item

    async def send_streaming_message(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        async for item in self._stream("send_streaming_message", *args, **kwargs):
            yield item

    async def send_task(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("send_task", *args, **kwargs)

    async def send_task_streaming(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        async for item in self._stream("send_task_streaming", *args, **kwargs):
            yield item

    async def get_task(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("get_task", *args, **kwargs)

    async def list_tasks(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("list_tasks", *args, **kwargs)

    async def subscribe(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async for item in self._stream("subscribe", *args, **kwargs):
            yield item

    async def resubscribe(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async for item in self._stream("resubscribe", *args, **kwargs):
            yield item

    async def get_task_status(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("get_task_status", *args, **kwargs)

    async def cancel_task(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("cancel_task", *args, **kwargs)

    async def __aenter__(self) -> Any:
        self.enter_calls += 1
        return self if self.entered is None else self.entered

    async def __aexit__(self, *args: Any, **kwargs: Any) -> Any:
        self.exit_calls.append((args, kwargs))
        return self.exit_result

    async def close(self, *args: Any, **kwargs: Any) -> Any:
        self.close_calls.append((args, kwargs))
        return self.close_result


def _single_outcome(runtime: RecordingRuntime) -> dict[str, Any]:
    assert len(runtime.interventions) == 1
    return payload(runtime.interventions[0])


@pytest.mark.parametrize(
    ("method", "args", "kwargs", "kind"),
    [
        ("get_agent_card", ("https://agent/card",), {"extended": True}, "a2a.discovery"),
        (
            "send_message",
            ({"messageId": "message-1", "contextId": "context-1"},),
            {"context": object()},
            "a2a.message",
        ),
        ("send_task", ({"id": "task-request"},), {"metadata": object()}, "a2a.message"),
        ("get_task", ({"taskId": "task-7"},), {"history_length": 4}, "a2a.task"),
        ("list_tasks", (), {"context_id": "context-4"}, "a2a.task"),
        ("get_task_status", ("task-8",), {"custom": object()}, "a2a.task"),
        ("cancel_task", ({"taskId": "task-9"},), {"reason": "test"}, "a2a.cancel"),
    ],
)
async def test_proxy_allow_forwards_exact_shape_once(
    method: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    kind: str,
) -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    client = FakeA2AClient()
    proxy = A2AAdapter(runtime).wrap_client(client)

    result = await getattr(proxy, method)(*args, **kwargs)

    assert result is client.results[method]
    assert len(client.calls) == 1
    called_method, forwarded_args, forwarded_kwargs = client.calls[0]
    assert called_method == method
    assert forwarded_args == args
    assert all(forwarded is original for forwarded, original in zip(forwarded_args, args, strict=True))
    assert forwarded_kwargs == kwargs
    assert all(forwarded_kwargs[key] is value for key, value in kwargs.items())
    before = runtime.decision_events[0]
    assert before.kind == kind
    assert before.phase == "before"
    assert before.classification is EventClassification.DECISION
    assert before.decision is not None
    assert before.decision.supported_reactions == frozenset(
        {Reaction.ALLOW, Reaction.LOG, Reaction.BLOCK, Reaction.REPLACE}
    )
    outcome = _single_outcome(runtime)
    assert outcome["reaction"] == "allow"
    assert outcome["success"] is True
    complete = runtime.of_kind(kind)[-1]
    assert complete.phase == "complete"
    assert complete.correlation.parent_event_id == before.event_id


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("get_agent_card", ("https://agent/card",)),
        ("send_message", ({"messageId": "blocked-message"},)),
        ("get_task", ({"taskId": "blocked-task"},)),
        ("cancel_task", ({"taskId": "blocked-cancel"},)),
    ],
)
async def test_proxy_block_prevents_every_downstream_side_effect(
    method: str,
    args: tuple[Any, ...],
) -> None:
    runtime = RecordingRuntime([Reaction.BLOCK])
    client = FakeA2AClient()

    with pytest.raises(OperationBlocked) as caught:
        await getattr(A2AAdapter(runtime).wrap(client), method)(*args)

    assert client.calls == []
    assert caught.value.event_id == runtime.decision_events[0].event_id
    outcome = _single_outcome(runtime)
    assert outcome["reaction"] == "block"
    assert outcome["details"]["request_dispatched"] is False


@pytest.mark.parametrize(
    ("args", "kwargs", "replacement", "expected_args", "expected_kwargs"),
    [
        (
            ({"messageId": "unsafe"},),
            {"context": "kept"},
            {"messageId": "safe"},
            ({"messageId": "safe"},),
            {"context": "kept"},
        ),
        (
            (),
            {"request": {"messageId": "unsafe"}, "context": "old"},
            {"request": {"messageId": "safe"}, "context": "new"},
            (),
            {"request": {"messageId": "safe"}, "context": "new"},
        ),
        (
            ({"messageId": "unsafe"},),
            {"discarded": True},
            {
                "args": [{"messageId": "safe"}],
                "kwargs": {"context": "enveloped"},
            },
            ({"messageId": "safe"},),
            {"context": "enveloped"},
        ),
    ],
)
async def test_proxy_replacement_forms_apply_exactly_once(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    replacement: Any,
    expected_args: tuple[Any, ...],
    expected_kwargs: dict[str, Any],
) -> None:
    runtime = RecordingRuntime([DecisionSpec(Reaction.REPLACE, replacement)])
    client = FakeA2AClient()

    result = await A2AAdapter(runtime).wrap(client).send_message(*args, **kwargs)

    assert result is client.results["send_message"]
    assert client.calls == [("send_message", expected_args, expected_kwargs)]
    outcome = _single_outcome(runtime)
    assert outcome["reaction"] == "replace"
    assert outcome["details"]["replacement_applied"] is True


@pytest.mark.parametrize(
    ("adapter_kwargs", "method", "args"),
    [
        ({"interpose": False}, "send_message", ({"messageId": "m-1"},)),
        ({"mode": "passive"}, "get_task", ({"taskId": "t-1"},)),
        ({"mode": "observation"}, "cancel_task", ({"taskId": "t-2"},)),
    ],
)
async def test_passive_proxy_never_decides_or_claims_enforcement(
    adapter_kwargs: dict[str, Any],
    method: str,
    args: tuple[Any, ...],
) -> None:
    runtime = RecordingRuntime([Reaction.BLOCK])
    client = FakeA2AClient()
    proxy = A2AAdapter(runtime, **adapter_kwargs).wrap(client)

    assert await getattr(proxy, method)(*args) is client.results[method]

    assert len(client.calls) == 1
    assert runtime.decision_events == []
    assert runtime.interventions == []
    assert runtime.decision_specs == [DecisionSpec(Reaction.BLOCK)]
    before = runtime.events[0]
    assert before.phase == "before"
    assert before.classification is EventClassification.OBSERVATION
    assert before.decision is None


async def test_message_response_emits_task_status_and_artifact_facets() -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    client = FakeA2AClient()
    response = {
        "task": {
            "id": "task-42",
            "status": {"state": "working"},
            "artifacts": [{"artifactId": "artifact-1", "name": "draft"}],
        }
    }
    client.results["send_message"] = response

    returned = (
        await A2AAdapter(runtime)
        .wrap(client)
        .send_message({"messageId": "message-42", "contextId": "context-42"})
    )

    assert returned is response
    task_event = runtime.of_kind("a2a.task")[-1]
    status_event = runtime.of_kind("a2a.status")[-1]
    artifact_event = runtime.of_kind("a2a.artifact")[-1]
    assert task_event.phase == "update"
    assert payload(task_event)["task"] == response["task"]
    assert status_event.phase == "update"
    assert payload(status_event) == {
        "task_id": "task-42",
        "status": {"state": "working"},
        "state": "working",
    }
    assert artifact_event.phase == "produced"
    assert payload(artifact_event)["task_id"] == "task-42"
    assert payload(artifact_event)["artifacts"] == response["task"]["artifacts"]
    before = runtime.decision_events[0]
    for event in (task_event, status_event, artifact_event):
        assert event.correlation.parent_event_id == before.event_id
        assert event.correlation.protocol_ids["a2a_task_id"] == "task-42"
        assert event.correlation.protocol_ids["a2a_message_id"] == "message-42"


async def test_task_response_emits_status_and_artifact_without_duplicate_task_facet() -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    client = FakeA2AClient()
    response = {
        "id": "task-3",
        "status": {"state": "completed"},
        "artifacts": [{"artifactId": "artifact-3"}],
    }
    client.results["get_task"] = response

    assert await A2AAdapter(runtime).wrap(client).get_task({"taskId": "task-3"}) is response

    task_events = runtime.of_kind("a2a.task")
    assert [event.phase for event in task_events] == ["before", "complete"]
    assert payload(runtime.of_kind("a2a.status")[0])["state"] == "completed"
    assert payload(runtime.of_kind("a2a.artifact")[0])["task_id"] == "task-3"


@pytest.mark.parametrize(
    "method",
    [
        "send_message_streaming",
        "send_streaming_message",
        "send_task_streaming",
        "subscribe",
        "resubscribe",
    ],
)
async def test_stream_proxy_yields_updates_once_and_records_lifecycle(method: str) -> None:
    runtime = RecordingRuntime([Reaction.LOG])
    client = FakeA2AClient()
    updates = [
        {
            "taskId": "task-stream",
            "status": {"state": "working"},
        },
        {
            "taskId": "task-stream",
            "artifact": {"artifactId": "artifact-stream"},
        },
    ]
    client.stream_results[method] = updates
    proxy = A2AAdapter(runtime).wrap(client)

    returned = [
        item async for item in getattr(proxy, method)({"taskId": "task-stream"}, metadata={"keep": True})
    ]

    assert returned == updates
    assert client.calls == [
        (
            method,
            ({"taskId": "task-stream"},),
            {"metadata": {"keep": True}},
        )
    ]
    main_kind = "a2a.message" if method.startswith("send") else "a2a.task"
    main_events = runtime.of_kind(main_kind)
    assert [event.phase for event in main_events] == [
        "before",
        "update",
        "update",
        "complete",
    ]
    assert _single_outcome(runtime)["reaction"] == "log"
    assert runtime.of_kind("a2a.status")
    assert runtime.of_kind("a2a.artifact")


async def test_blocked_stream_never_starts_wrapped_generator() -> None:
    runtime = RecordingRuntime([Reaction.BLOCK])
    client = FakeA2AClient()
    client.stream_results["subscribe"] = [{"status": {"state": "working"}}]
    stream = A2AAdapter(runtime).wrap(client).subscribe({"taskId": "task-blocked"})

    with pytest.raises(OperationBlocked):
        _ = [item async for item in stream]

    assert client.calls == []
    assert _single_outcome(runtime)["details"]["request_dispatched"] is False


async def test_replaced_stream_invokes_once_with_replacement_request() -> None:
    runtime = RecordingRuntime(
        [
            DecisionSpec(
                Reaction.REPLACE,
                {"request": {"taskId": "safe-task"}, "context": {"safe": True}},
            )
        ]
    )
    client = FakeA2AClient()
    client.stream_results["subscribe"] = [{"taskId": "safe-task"}]

    results = [
        item
        async for item in A2AAdapter(runtime)
        .wrap(client)
        .subscribe(
            {"taskId": "unsafe-task"},
            context={"safe": False},
        )
    ]

    assert results == [{"taskId": "safe-task"}]
    assert client.calls == [
        (
            "subscribe",
            ({"taskId": "safe-task"},),
            {"context": {"safe": True}},
        )
    ]
    assert _single_outcome(runtime)["reaction"] == "replace"


async def test_cancel_operation_has_dedicated_kind_and_task_correlation() -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    client = FakeA2AClient()
    result = {
        "id": "task-cancel",
        "status": {"state": "canceled"},
    }
    client.results["cancel_task"] = result

    assert await A2AAdapter(runtime).wrap(client).cancel_task({"taskId": "task-cancel"}) is result

    cancel_events = runtime.of_kind("a2a.cancel")
    assert [event.phase for event in cancel_events] == ["before", "complete"]
    assert cancel_events[0].correlation.protocol_ids["a2a_task_id"] == "task-cancel"
    status_event = runtime.of_kind("a2a.status")[0]
    assert payload(status_event)["state"] == "canceled"


@pytest.mark.parametrize(
    ("method", "stream"),
    [
        ("send_message", False),
        ("send_message_streaming", True),
        ("get_task", False),
        ("cancel_task", False),
    ],
)
async def test_transport_failure_is_preserved_and_audited(
    method: str,
    stream: bool,
) -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    client = FakeA2AClient()
    expected = ConnectionError(f"{method} failed")
    client.errors[method] = expected
    operation = getattr(A2AAdapter(runtime).wrap(client), method)({"taskId": "task-error"})

    with pytest.raises(ConnectionError) as caught:
        if stream:
            _ = [item async for item in operation]
        else:
            await operation

    assert caught.value is expected
    assert len(client.calls) == 1
    failure = runtime.of_kind("a2a.failure")[-1]
    assert failure.phase == "error"
    failure_payload = payload(failure)
    assert failure_payload["method"] == method
    assert failure_payload["error"] == {
        "type": "ConnectionError",
        "message": f"{method} failed",
    }
    assert len(runtime.interventions) == 1


async def test_cancellation_is_preserved_and_audited() -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    client = FakeA2AClient()
    expected = asyncio.CancelledError()
    client.errors["send_message"] = expected

    with pytest.raises(asyncio.CancelledError) as caught:
        await A2AAdapter(runtime).wrap(client).send_message({"messageId": "cancelled-message"})

    assert caught.value is expected
    assert len(client.calls) == 1
    failure = runtime.of_kind("a2a.failure")[-1]
    assert failure.phase == "cancelled"
    assert payload(failure)["error"] is None


async def test_correlation_and_context_propagate_message_context_and_task_ids() -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    client = FakeA2AClient()
    outer = RuntimeContext(
        scope=Scope(trace_id="trace-a2a", node="delegate"),
        correlation=Correlation(
            operation_id="outer-operation",
            protocol_ids={"tenant": "lab"},
        ),
    )
    request = {
        "message": {
            "messageId": "message-nested",
            "contextId": "context-nested",
            "taskId": "task-nested",
        }
    }

    with bind_context(outer):
        await A2AAdapter(runtime).wrap(client).send_message(request)

    before = runtime.decision_events[0]
    assert before.scope == outer.scope
    assert before.correlation.operation_id == "message-nested"
    assert before.correlation.protocol_ids == {
        "tenant": "lab",
        "a2a_method": "send_message",
        "a2a_message_id": "message-nested",
        "a2a_context_id": "context-nested",
        "a2a_task_id": "task-nested",
    }
    wire = client.contexts[0]
    assert wire.scope == outer.scope
    assert wire.correlation.parent_event_id == before.event_id
    assert wire.correlation.operation_id == "message-nested"


@dataclass
class InterceptorArgs:
    method: str
    input: Any = None
    agent_card: Any = None
    result: Any = None


async def test_interceptor_allow_and_after_emit_facets() -> None:
    runtime = RecordingRuntime([Reaction.ALLOW])
    interceptor = A2AAdapter(runtime).interceptor()
    request = {"messageId": "interceptor-message"}
    before_args = InterceptorArgs(
        method="send_message",
        input=request,
        agent_card={"name": "agent"},
    )

    await interceptor.before(before_args)
    assert before_args.input is request
    result = {
        "task": {
            "id": "interceptor-task",
            "status": {"state": "working"},
            "artifacts": [{"artifactId": "interceptor-artifact"}],
        }
    }
    await interceptor.after(InterceptorArgs(method="send_message", result=result))

    assert _single_outcome(runtime)["reaction"] == "allow"
    message_events = runtime.of_kind("a2a.message")
    assert [event.phase for event in message_events] == ["before", "update"]
    assert runtime.of_kind("a2a.task")
    assert runtime.of_kind("a2a.status")
    assert runtime.of_kind("a2a.artifact")


async def test_interceptor_replace_mutates_only_input() -> None:
    replacement = {"request": {"messageId": "safe"}}
    runtime = RecordingRuntime([DecisionSpec(Reaction.REPLACE, replacement)])
    interceptor = A2AAdapter(runtime).interceptor()
    args = InterceptorArgs(
        method="send_message",
        input={"messageId": "unsafe"},
        agent_card={"name": "unchanged"},
    )

    await interceptor.before(args)

    assert args.input == {"messageId": "safe"}
    assert args.agent_card == {"name": "unchanged"}
    assert _single_outcome(runtime)["reaction"] == "replace"


async def test_interceptor_rejects_envelope_that_cannot_fit_official_input_slot() -> None:
    runtime = RecordingRuntime(
        [
            DecisionSpec(
                Reaction.REPLACE,
                {"args": [{"messageId": "one"}, {"extra": "two"}]},
            )
        ]
    )
    interceptor = A2AAdapter(runtime).interceptor()

    with pytest.raises(ProtocolError, match="exactly one request"):
        await interceptor.before(InterceptorArgs(method="send_message", input={"messageId": "old"}))

    outcome = _single_outcome(runtime)
    assert outcome["success"] is False
    assert outcome["details"]["request_dispatched"] is False


async def test_blocked_interceptor_raises_before_transport_can_run() -> None:
    runtime = RecordingRuntime([Reaction.BLOCK])
    interceptor = A2AAdapter(runtime).interceptor()
    downstream_calls = 0

    with pytest.raises(OperationBlocked):
        await interceptor.before(InterceptorArgs(method="cancel_task", input={"taskId": "task"}))
        downstream_calls += 1

    assert downstream_calls == 0
    assert _single_outcome(runtime)["details"]["request_dispatched"] is False


async def test_passive_interceptor_never_changes_input_or_claims_enforcement() -> None:
    runtime = RecordingRuntime([Reaction.BLOCK])
    interceptor = A2AAdapter(runtime, mode="passive").interceptor()
    request = {"messageId": "unchanged"}
    args = InterceptorArgs(method="send_message", input=request)

    await interceptor.before(args)
    await interceptor.after(
        InterceptorArgs(
            method="send_message",
            result={"status": {"state": "working"}},
        )
    )

    assert args.input is request
    assert runtime.decision_events == []
    assert runtime.interventions == []
    assert runtime.decision_specs == [DecisionSpec(Reaction.BLOCK)]
    assert runtime.events[0].classification is EventClassification.OBSERVATION


async def test_interceptor_after_without_before_is_still_observed() -> None:
    runtime = RecordingRuntime()
    interceptor = A2AAdapter(runtime, interpose=False).interceptor()

    await interceptor.after(
        InterceptorArgs(
            method="get_task",
            result={"id": "task-after-only", "status": {"state": "working"}},
        )
    )

    task_events = runtime.of_kind("a2a.task")
    assert [event.phase for event in task_events] == ["before", "complete"]
    assert payload(task_events[0])["interceptor_after_only"] is True
    assert runtime.decision_events == []
    assert runtime.interventions == []


def test_install_interceptor_appends_once_and_rejects_unsupported_client() -> None:
    runtime = RecordingRuntime()
    adapter = A2AAdapter(runtime)
    client = FakeA2AClient()

    installed = adapter.install_interceptor(client, interpose=False)

    assert client._interceptors == [installed]
    assert installed.interpose is False
    with pytest.raises(ProtocolError, match="mutable interceptor list"):
        adapter.install_interceptor(SimpleNamespace())


async def test_proxy_context_manager_close_and_attributes_forward_exactly() -> None:
    runtime = RecordingRuntime()
    outer = FakeA2AClient()
    entered = FakeA2AClient()
    entered.exit_result = object()
    entered.close_result = object()
    outer.entered = entered
    proxy = A2AAdapter(runtime).wrap(outer)

    assert proxy.extra_attribute is outer.extra_attribute
    assert await proxy.__aenter__() is proxy
    assert outer.enter_calls == 1
    assert proxy.__wrapped__ is entered
    exc_type = RuntimeError
    exc = RuntimeError("body")
    traceback = object()
    exit_marker = object()
    assert (
        await proxy.__aexit__(
            exc_type,
            exc,
            traceback,
            marker=exit_marker,
        )
        is entered.exit_result
    )
    assert entered.exit_calls == [((exc_type, exc, traceback), {"marker": exit_marker})]
    close_marker = object()
    assert await proxy.close("reason", marker=close_marker) is entered.close_result
    assert entered.close_calls == [(("reason",), {"marker": close_marker})]


async def test_unadvertised_reaction_fails_without_request_dispatch() -> None:
    runtime = RecordingRuntime([Reaction.PAUSE])
    client = FakeA2AClient()

    with pytest.raises(ProtocolError, match="cannot apply reaction 'pause'"):
        await A2AAdapter(runtime).wrap(client).send_message({"messageId": "m"})

    assert client.calls == []
    outcome = _single_outcome(runtime)
    assert outcome["reaction"] == "pause"
    assert outcome["success"] is False


@pytest.mark.skipif(
    importlib.util.find_spec("a2a") is None,
    reason="optional a2a SDK is not installed",
)
async def test_real_a2a_sdk_request_model_forwards_unchanged() -> None:
    from a2a.types import Message, Part, Role, SendMessageRequest

    message = Message(
        message_id="real-sdk-message",
        role=Role.ROLE_USER,
        parts=[Part(text="hello")],
    )
    request = SendMessageRequest(message=message)
    runtime = RecordingRuntime([Reaction.ALLOW])
    client = FakeA2AClient()

    returned = await A2AAdapter(runtime).wrap(client).send_message(request)

    assert returned is client.results["send_message"]
    assert client.calls[0][1][0] is request
    assert runtime.decision_events[0].correlation.protocol_ids["a2a_message_id"] == "real-sdk-message"
