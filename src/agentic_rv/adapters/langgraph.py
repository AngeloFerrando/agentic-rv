"""LangGraph integration without a mandatory LangGraph dependency.

The adapter deliberately uses LangChain's callback protocol structurally: this
module can be imported when neither ``langgraph`` nor ``langchain-core`` is
installed.  A callback handler provides broad, passive visibility, while graph
and native-tool wrappers provide the smaller set of boundaries at which an
operation can still be allowed, blocked, or replaced.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from agentic_rv.adapters.base import BaseAdapter
from agentic_rv.context import RuntimeContext, bind_context, current_context
from agentic_rv.errors import OperationBlocked, ProtocolError
from agentic_rv.models import (
    CanonicalEvent,
    Correlation,
    Decision,
    Reaction,
    Scope,
    thaw_json,
)
from agentic_rv.runtime import Runtime

T = TypeVar("T")

_INTERPOSING_REACTIONS = frozenset({Reaction.ALLOW, Reaction.LOG, Reaction.BLOCK, Reaction.REPLACE})
_CALLBACK_KEYS = {
    "run_id",
    "parent_run_id",
    "tags",
    "metadata",
    "name",
}


@dataclass(frozen=True, slots=True)
class _RunRecord:
    kind: str
    start_event_id: str
    scope: Scope


class LangGraphAdapter(BaseAdapter):
    """Create passive callbacks and interposing wrappers for LangGraph.

    The callback API is observation-only because LangChain callbacks do not
    expose a portable, pre-invocation replacement contract.  ``wrap_graph`` and
    ``guard_tool`` are true control boundaries and therefore advertise only the
    reactions they can faithfully enforce: allow, log, block, and replace.
    """

    adapter_type = "langgraph"

    def __init__(
        self,
        runtime: Runtime,
        *,
        adapter_id: str | None = None,
        decision_timeout_ms: int = 1000,
    ) -> None:
        super().__init__(
            runtime,
            adapter_id=adapter_id,
            decision_timeout_ms=decision_timeout_ms,
        )
        self._handler = LangGraphCallbackHandler(self)

    def callback_handler(self) -> LangGraphCallbackHandler:
        """Return the reusable, SDK-compatible passive callback handler."""

        return self._handler

    @property
    def handler(self) -> LangGraphCallbackHandler:
        """Alias convenient for ``config={"callbacks": [adapter.handler]}``."""

        return self._handler

    def wrap_graph(self, graph: T) -> LangGraphGraphProxy[T]:
        """Wrap a compiled graph and inject this adapter's callback handler."""

        return LangGraphGraphProxy(graph, self)

    def wrap(self, graph: T) -> LangGraphGraphProxy[T]:
        """Alias for :meth:`wrap_graph`."""

        return self.wrap_graph(graph)

    def guard_tool(
        self,
        tool: Callable[..., Any],
        *,
        name: str | None = None,
    ) -> Callable[..., Any]:
        """Guard a plain synchronous or asynchronous native tool callable.

        Replacement proposals use either ``{"args": [...], "kwargs": {...}}``
        for a full call replacement or a mapping of keyword arguments.  A
        blocked tool is never called.
        """

        tool_name = name or getattr(tool, "__name__", type(tool).__name__)
        if inspect.iscoroutinefunction(tool) or inspect.iscoroutinefunction(type(tool).__call__):

            @functools.wraps(tool)
            async def async_guard(*args: Any, **kwargs: Any) -> Any:
                original_args = tuple(args)
                original_kwargs = dict(kwargs)
                correlation = _correlation(
                    "tool",
                    protocol_ids={"langgraph_tool": tool_name},
                )
                event, decision = await self.request_decision(
                    kind="langgraph.tool",
                    payload={
                        "tool": tool_name,
                        "call": {"args": original_args, "kwargs": original_kwargs},
                    },
                    correlation=correlation,
                    supported_reactions=_INTERPOSING_REACTIONS,
                )
                call_args, call_kwargs = await _apply_async_decision(
                    self,
                    event,
                    decision,
                    original_args,
                    original_kwargs,
                    operation=f"tool {tool_name!r}",
                    replacement=_replace_callable_call,
                )
                context = _child_context(event)
                try:
                    with bind_context(context):
                        result = await tool(*call_args, **call_kwargs)
                except asyncio.CancelledError:
                    self.publish(
                        kind="langgraph.tool",
                        phase="cancelled",
                        payload={"tool": tool_name},
                        scope=event.scope,
                        correlation=_after(event),
                    )
                    raise
                except BaseException as exc:
                    self.publish(
                        kind=_error_kind("langgraph.tool", exc),
                        phase="error",
                        payload={"tool": tool_name, "error": exc},
                        scope=event.scope,
                        correlation=_after(event),
                    )
                    raise
                await self.emit(
                    kind="langgraph.tool",
                    phase="complete",
                    payload={"tool": tool_name, "result": result},
                    scope=event.scope,
                    correlation=_after(event),
                )
                return result

            return async_guard

        @functools.wraps(tool)
        def sync_guard(*args: Any, **kwargs: Any) -> Any:
            original_args = tuple(args)
            original_kwargs = dict(kwargs)
            correlation = _correlation(
                "tool",
                protocol_ids={"langgraph_tool": tool_name},
            )
            event, decision = self.request_decision_sync(
                kind="langgraph.tool",
                payload={
                    "tool": tool_name,
                    "call": {"args": original_args, "kwargs": original_kwargs},
                },
                correlation=correlation,
                supported_reactions=_INTERPOSING_REACTIONS,
            )
            call_args, call_kwargs = _apply_sync_decision(
                self,
                event,
                decision,
                original_args,
                original_kwargs,
                operation=f"tool {tool_name!r}",
                replacement=_replace_callable_call,
            )
            context = _child_context(event)
            try:
                with bind_context(context):
                    result = tool(*call_args, **call_kwargs)
            except BaseException as exc:
                self.publish(
                    kind=_error_kind("langgraph.tool", exc),
                    phase="error",
                    payload={"tool": tool_name, "error": exc},
                    scope=event.scope,
                    correlation=_after(event),
                )
                raise
            self.publish(
                kind="langgraph.tool",
                phase="complete",
                payload={"tool": tool_name, "result": result},
                scope=event.scope,
                correlation=_after(event),
            )
            return result

        return sync_guard


class LangGraphCallbackHandler:
    """Duck-typed ``BaseCallbackHandler`` emitting passive canonical events.

    No optional SDK class is imported.  The attributes and method signatures
    below intentionally mirror ``langchain_core.callbacks.BaseCallbackHandler``
    so the object can be placed directly in a Runnable ``callbacks`` list.
    Callback events are submitted non-blockingly to avoid perturbing graph
    scheduling.
    """

    raise_error = False
    run_inline = True

    def __init__(self, adapter: LangGraphAdapter) -> None:
        self.adapter = adapter
        self._runs: dict[str, _RunRecord] = {}
        self._lock = threading.RLock()

    @property
    def ignore_llm(self) -> bool:
        return False

    @property
    def ignore_retry(self) -> bool:
        return False

    @property
    def ignore_chain(self) -> bool:
        return False

    @property
    def ignore_agent(self) -> bool:
        return False

    @property
    def ignore_retriever(self) -> bool:
        return False

    @property
    def ignore_chat_model(self) -> bool:
        return False

    @property
    def ignore_custom_event(self) -> bool:
        return False

    def on_chain_start(
        self,
        serialized: Mapping[str, Any] | None,
        inputs: Any,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Sequence[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        kind = _chain_kind(metadata, parent_run_id)
        event = self._start(
            kind,
            run_id,
            parent_run_id,
            payload={"serialized": serialized, "inputs": inputs},
            tags=tags,
            metadata=metadata,
            extra=kwargs,
        )
        triggers = _mapping(metadata).get("langgraph_triggers")
        if triggers:
            self.adapter.publish(
                kind="langgraph.route",
                phase="selected",
                payload={"triggers": triggers},
                scope=event.scope,
                correlation=_after(event),
            )

    def on_chain_end(
        self,
        outputs: Any,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        self._finish(
            run_id,
            parent_run_id,
            default_kind="langgraph.run",
            phase="complete",
            payload={"outputs": outputs, **_without_callback_keys(kwargs)},
        )

    def on_chain_error(
        self,
        error: BaseException,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        kind = _error_kind(self._kind_for(run_id, "langgraph.run"), error)
        self._finish(
            run_id,
            parent_run_id,
            default_kind=kind,
            phase="error",
            payload={"error": error, **_without_callback_keys(kwargs)},
            override_kind=kind,
        )

    def on_llm_start(
        self,
        serialized: Mapping[str, Any],
        prompts: list[str],
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Sequence[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        self._start(
            "langgraph.model",
            run_id,
            parent_run_id,
            payload={"serialized": serialized, "prompts": prompts},
            tags=tags,
            metadata=metadata,
            extra=kwargs,
        )

    def on_chat_model_start(
        self,
        serialized: Mapping[str, Any],
        messages: list[list[Any]],
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Sequence[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        self._start(
            "langgraph.model",
            run_id,
            parent_run_id,
            payload={"serialized": serialized, "messages": messages, "chat": True},
            tags=tags,
            metadata=metadata,
            extra=kwargs,
        )

    def on_llm_new_token(
        self,
        token: str,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        self._event_for_run(
            "langgraph.model.token",
            "stream",
            run_id,
            parent_run_id,
            {"token": token, **_without_callback_keys(kwargs)},
        )

    def on_stream_event(
        self,
        event: Any,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Sequence[str] | None = None,
        **kwargs: Any,
    ) -> None:
        """Observe LangChain's event-granular model streaming protocol."""

        self._event_for_run(
            "langgraph.model.stream",
            "stream",
            run_id,
            parent_run_id,
            {
                "event": event,
                "tags": tags,
                **_without_callback_keys(kwargs),
            },
        )

    def on_llm_end(
        self,
        response: Any,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        self._finish(
            run_id,
            parent_run_id,
            default_kind="langgraph.model",
            phase="complete",
            payload={"response": response, **_without_callback_keys(kwargs)},
        )

    def on_llm_error(
        self,
        error: BaseException,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        self._finish(
            run_id,
            parent_run_id,
            default_kind=_error_kind("langgraph.model", error),
            phase="error",
            payload={"error": error, **_without_callback_keys(kwargs)},
            override_kind=_error_kind("langgraph.model", error),
        )

    def on_tool_start(
        self,
        serialized: Mapping[str, Any],
        input_str: str,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Sequence[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        inputs: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        self._start(
            "langgraph.tool",
            run_id,
            parent_run_id,
            payload={
                "serialized": serialized,
                "input": input_str,
                "inputs": inputs,
            },
            tags=tags,
            metadata=metadata,
            extra=kwargs,
        )

    def on_tool_end(
        self,
        output: Any,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        self._finish(
            run_id,
            parent_run_id,
            default_kind="langgraph.tool",
            phase="complete",
            payload={"output": output, **_without_callback_keys(kwargs)},
        )

    def on_tool_error(
        self,
        error: BaseException,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        self._finish(
            run_id,
            parent_run_id,
            default_kind=_error_kind("langgraph.tool", error),
            phase="error",
            payload={"error": error, **_without_callback_keys(kwargs)},
            override_kind=_error_kind("langgraph.tool", error),
        )

    def on_retriever_start(
        self,
        serialized: Mapping[str, Any],
        query: str,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        tags: Sequence[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        self._start(
            "langgraph.retriever",
            run_id,
            parent_run_id,
            payload={"serialized": serialized, "query": query},
            tags=tags,
            metadata=metadata,
            extra=kwargs,
        )

    def on_retriever_end(
        self,
        documents: Sequence[Any],
        *,
        run_id: Any,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        self._finish(
            run_id,
            parent_run_id,
            default_kind="langgraph.retriever",
            phase="complete",
            payload={"documents": documents, **_without_callback_keys(kwargs)},
        )

    def on_retriever_error(
        self,
        error: BaseException,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        self._finish(
            run_id,
            parent_run_id,
            default_kind="langgraph.retriever",
            phase="error",
            payload={"error": error, **_without_callback_keys(kwargs)},
        )

    def on_agent_action(
        self,
        action: Any,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        self._event_for_run(
            "langgraph.agent.action",
            "observed",
            run_id,
            parent_run_id,
            {"action": action, **_without_callback_keys(kwargs)},
        )

    def on_agent_finish(
        self,
        finish: Any,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        self._event_for_run(
            "langgraph.agent",
            "complete",
            run_id,
            parent_run_id,
            {"finish": finish, **_without_callback_keys(kwargs)},
        )

    def on_custom_event(
        self,
        name: str,
        data: Any,
        *,
        run_id: Any,
        tags: Sequence[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        lowered = name.lower()
        if "checkpoint" in lowered:
            kind = "langgraph.checkpoint"
        elif "interrupt" in lowered:
            kind = "langgraph.interrupt"
        elif "route" in lowered or "branch" in lowered:
            kind = "langgraph.route"
        elif "state" in lowered:
            kind = "langgraph.state"
        else:
            kind = "langgraph.custom"
        self._event_for_run(
            kind,
            "observed",
            run_id,
            None,
            {
                "name": name,
                "data": data,
                "tags": tags,
                "metadata": metadata,
                **_without_callback_keys(kwargs),
            },
        )

    def on_text(
        self,
        text: str,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        self._event_for_run(
            "langgraph.text",
            "observed",
            run_id,
            parent_run_id,
            {"text": text, **_without_callback_keys(kwargs)},
        )

    def on_retry(
        self,
        retry_state: Any,
        *,
        run_id: Any,
        parent_run_id: Any = None,
        **kwargs: Any,
    ) -> None:
        self._event_for_run(
            "langgraph.retry",
            "observed",
            run_id,
            parent_run_id,
            {"retry_state": retry_state, **_without_callback_keys(kwargs)},
        )

    def _start(
        self,
        kind: str,
        run_id: Any,
        parent_run_id: Any,
        *,
        payload: Mapping[str, Any],
        tags: Sequence[str] | None,
        metadata: Mapping[str, Any] | None,
        extra: Mapping[str, Any],
    ) -> CanonicalEvent:
        run_key = str(run_id)
        scope = _callback_scope(run_id, metadata)
        parent_event_id = self._start_event_id(parent_run_id)
        correlation = _correlation(
            kind,
            operation_id=run_key,
            parent_event_id=parent_event_id,
            protocol_ids=_callback_protocol_ids(
                run_id,
                parent_run_id,
                metadata,
            ),
        )
        event = self.adapter.publish(
            kind=kind,
            phase="start",
            payload={
                **payload,
                "tags": tags,
                **_without_callback_keys(extra),
            },
            metadata={"callback": True},
            scope=scope,
            correlation=correlation,
        )
        with self._lock:
            self._runs[run_key] = _RunRecord(kind, event.event_id, scope)
        checkpoint_ns = _mapping(metadata).get("checkpoint_ns") or _mapping(
            _mapping(metadata).get("configurable")
        ).get("checkpoint_ns")
        if checkpoint_ns:
            self.adapter.publish(
                kind="langgraph.checkpoint",
                phase="observed",
                payload={"namespace": checkpoint_ns},
                scope=scope,
                correlation=_after(event),
            )
        return event

    def _finish(
        self,
        run_id: Any,
        parent_run_id: Any,
        *,
        default_kind: str,
        phase: str,
        payload: Mapping[str, Any],
        override_kind: str | None = None,
    ) -> None:
        run_key = str(run_id)
        with self._lock:
            record = self._runs.pop(run_key, None)
        kind = override_kind or (record.kind if record else default_kind)
        parent_event_id = record.start_event_id if record else self._start_event_id(parent_run_id)
        scope = record.scope if record else _callback_scope(run_id, None)
        self.adapter.publish(
            kind=kind,
            phase=phase,
            payload=payload,
            metadata={"callback": True},
            scope=scope,
            correlation=_correlation(
                kind,
                operation_id=run_key,
                parent_event_id=parent_event_id,
                causal_event_ids=(parent_event_id,) if parent_event_id else (),
                protocol_ids=_callback_protocol_ids(run_id, parent_run_id, None),
            ),
        )

    def _event_for_run(
        self,
        kind: str,
        phase: str,
        run_id: Any,
        parent_run_id: Any,
        payload: Mapping[str, Any],
    ) -> None:
        run_key = str(run_id)
        with self._lock:
            record = self._runs.get(run_key)
        parent_event_id = record.start_event_id if record else self._start_event_id(parent_run_id)
        self.adapter.publish(
            kind=kind,
            phase=phase,
            payload=payload,
            metadata={"callback": True},
            scope=record.scope if record else _callback_scope(run_id, None),
            correlation=_correlation(
                kind,
                operation_id=run_key,
                parent_event_id=parent_event_id,
                causal_event_ids=(parent_event_id,) if parent_event_id else (),
                protocol_ids=_callback_protocol_ids(run_id, parent_run_id, None),
            ),
        )

    def _kind_for(self, run_id: Any, default: str) -> str:
        with self._lock:
            record = self._runs.get(str(run_id))
        return record.kind if record else default

    def _start_event_id(self, run_id: Any) -> str | None:
        if run_id is None:
            return None
        with self._lock:
            record = self._runs.get(str(run_id))
        return record.start_event_id if record else None


class LangGraphGraphProxy(Generic[T]):
    """Transparent proxy around a compiled LangGraph runnable.

    Runnable configuration is shallow-copied before the callback is appended;
    caller-owned configuration is never mutated.  Graph input replacement uses
    a direct replacement value, ``{"input": value}``, or the generic
    ``{"args": [...], "kwargs": {...}}`` call envelope.
    """

    def __init__(self, graph: T, adapter: LangGraphAdapter) -> None:
        self.__wrapped__ = graph
        self.adapter = adapter

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__wrapped__, name)

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        return self._invoke_sync("invoke", args, kwargs)

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke_async("ainvoke", args, kwargs)

    def batch(self, *args: Any, **kwargs: Any) -> Any:
        return self._invoke_sync("batch", args, kwargs)

    async def abatch(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke_async("abatch", args, kwargs)

    def stream(self, *args: Any, **kwargs: Any) -> Iterator[Any]:
        return self._stream_sync("stream", args, kwargs)

    async def astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async for item in self._stream_async("astream", args, kwargs):
            yield item

    def get_state(self, *args: Any, **kwargs: Any) -> Any:
        return self._observe_sync("get_state", "langgraph.state", args, kwargs)

    async def aget_state(self, *args: Any, **kwargs: Any) -> Any:
        return await self._observe_async("aget_state", "langgraph.state", args, kwargs)

    def update_state(self, *args: Any, **kwargs: Any) -> Any:
        return self._invoke_sync(
            "update_state",
            args,
            kwargs,
            kind="langgraph.state",
            inject_callback=False,
            replacement=_replace_state_call,
        )

    async def aupdate_state(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke_async(
            "aupdate_state",
            args,
            kwargs,
            kind="langgraph.state",
            inject_callback=False,
            replacement=_replace_state_call,
        )

    def get_state_history(self, *args: Any, **kwargs: Any) -> Iterator[Any]:
        wrapped: Any = self.__wrapped__
        method = wrapped.get_state_history

        def iterate() -> Iterator[Any]:
            correlation = _correlation("checkpoint")
            start = self.adapter.publish(
                kind="langgraph.checkpoint",
                phase="start",
                payload=_call_payload("get_state_history", args, kwargs),
                correlation=correlation,
            )
            try:
                for item in method(*args, **kwargs):
                    self.adapter.publish(
                        kind="langgraph.checkpoint",
                        phase="observed",
                        payload={"checkpoint": item},
                        scope=start.scope,
                        correlation=_after(start),
                    )
                    yield item
            except GeneratorExit:
                self._publish_cancelled("langgraph.checkpoint", start)
                raise
            except BaseException as exc:
                self._publish_error("langgraph.checkpoint", start, exc)
                raise
            self.adapter.publish(
                kind="langgraph.checkpoint",
                phase="complete",
                scope=start.scope,
                correlation=_after(start),
            )

        return iterate()

    async def aget_state_history(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        wrapped: Any = self.__wrapped__
        method = wrapped.aget_state_history
        correlation = _correlation("checkpoint")
        start = await self.adapter.emit(
            kind="langgraph.checkpoint",
            phase="start",
            payload=_call_payload("aget_state_history", args, kwargs),
            correlation=correlation,
        )
        try:
            async for item in method(*args, **kwargs):
                await self.adapter.emit(
                    kind="langgraph.checkpoint",
                    phase="observed",
                    payload={"checkpoint": item},
                    scope=start.scope,
                    correlation=_after(start),
                )
                yield item
        except (asyncio.CancelledError, GeneratorExit):
            self._publish_cancelled("langgraph.checkpoint", start)
            raise
        except BaseException as exc:
            self._publish_error("langgraph.checkpoint", start, exc)
            raise
        await self.adapter.emit(
            kind="langgraph.checkpoint",
            phase="complete",
            scope=start.scope,
            correlation=_after(start),
        )

    def _invoke_sync(
        self,
        method_name: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
        *,
        kind: str = "langgraph.run",
        inject_callback: bool = True,
        replacement: Callable[
            [tuple[Any, ...], dict[str, Any], Any],
            tuple[tuple[Any, ...], dict[str, Any]],
        ]
        | None = None,
    ) -> Any:
        event, decision = self.adapter.request_decision_sync(
            kind=kind,
            payload=_call_payload(method_name, args, kwargs),
            correlation=_correlation(method_name),
            supported_reactions=_INTERPOSING_REACTIONS,
        )
        call_args, call_kwargs = _apply_sync_decision(
            self.adapter,
            event,
            decision,
            args,
            dict(kwargs),
            operation=f"graph {method_name}",
            replacement=replacement or _replace_graph_call,
        )
        if inject_callback:
            call_args, call_kwargs = _inject_callback(
                call_args,
                call_kwargs,
                self.adapter.handler,
            )
        method = getattr(self.__wrapped__, method_name)
        try:
            with bind_context(_child_context(event)):
                result = method(*call_args, **call_kwargs)
        except BaseException as exc:
            self._publish_error(kind, event, exc)
            raise
        self.adapter.publish(
            kind=kind,
            phase="complete",
            payload={"method": method_name, "result": result},
            scope=event.scope,
            correlation=_after(event),
        )
        return result

    async def _invoke_async(
        self,
        method_name: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
        *,
        kind: str = "langgraph.run",
        inject_callback: bool = True,
        replacement: Callable[
            [tuple[Any, ...], dict[str, Any], Any],
            tuple[tuple[Any, ...], dict[str, Any]],
        ]
        | None = None,
    ) -> Any:
        event, decision = await self.adapter.request_decision(
            kind=kind,
            payload=_call_payload(method_name, args, kwargs),
            correlation=_correlation(method_name),
            supported_reactions=_INTERPOSING_REACTIONS,
        )
        call_args, call_kwargs = await _apply_async_decision(
            self.adapter,
            event,
            decision,
            args,
            dict(kwargs),
            operation=f"graph {method_name}",
            replacement=replacement or _replace_graph_call,
        )
        if inject_callback:
            call_args, call_kwargs = _inject_callback(
                call_args,
                call_kwargs,
                self.adapter.handler,
            )
        method = getattr(self.__wrapped__, method_name)
        try:
            with bind_context(_child_context(event)):
                result = await method(*call_args, **call_kwargs)
        except asyncio.CancelledError:
            self._publish_cancelled(kind, event)
            raise
        except BaseException as exc:
            self._publish_error(kind, event, exc)
            raise
        await self.adapter.emit(
            kind=kind,
            phase="complete",
            payload={"method": method_name, "result": result},
            scope=event.scope,
            correlation=_after(event),
        )
        return result

    def _stream_sync(
        self,
        method_name: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
    ) -> Iterator[Any]:
        event, decision = self.adapter.request_decision_sync(
            kind="langgraph.run",
            payload=_call_payload(method_name, args, kwargs),
            correlation=_correlation(method_name),
            supported_reactions=_INTERPOSING_REACTIONS,
        )
        call_args, call_kwargs = _apply_sync_decision(
            self.adapter,
            event,
            decision,
            args,
            dict(kwargs),
            operation=f"graph {method_name}",
            replacement=_replace_graph_call,
        )
        call_args, call_kwargs = _inject_callback(
            call_args,
            call_kwargs,
            self.adapter.handler,
        )
        method = getattr(self.__wrapped__, method_name)

        def iterate() -> Iterator[Any]:
            try:
                with bind_context(_child_context(event)):
                    yield from method(*call_args, **call_kwargs)
            except GeneratorExit:
                self._publish_cancelled("langgraph.run", event)
                raise
            except BaseException as exc:
                self._publish_error("langgraph.run", event, exc)
                raise
            self.adapter.publish(
                kind="langgraph.run",
                phase="complete",
                payload={"method": method_name},
                scope=event.scope,
                correlation=_after(event),
            )

        return iterate()

    async def _stream_async(
        self,
        method_name: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
    ) -> AsyncIterator[Any]:
        event, decision = await self.adapter.request_decision(
            kind="langgraph.run",
            payload=_call_payload(method_name, args, kwargs),
            correlation=_correlation(method_name),
            supported_reactions=_INTERPOSING_REACTIONS,
        )
        call_args, call_kwargs = await _apply_async_decision(
            self.adapter,
            event,
            decision,
            args,
            dict(kwargs),
            operation=f"graph {method_name}",
            replacement=_replace_graph_call,
        )
        call_args, call_kwargs = _inject_callback(
            call_args,
            call_kwargs,
            self.adapter.handler,
        )
        method = getattr(self.__wrapped__, method_name)
        try:
            with bind_context(_child_context(event)):
                async for item in method(*call_args, **call_kwargs):
                    yield item
        except (asyncio.CancelledError, GeneratorExit):
            self._publish_cancelled("langgraph.run", event)
            raise
        except BaseException as exc:
            self._publish_error("langgraph.run", event, exc)
            raise
        await self.adapter.emit(
            kind="langgraph.run",
            phase="complete",
            payload={"method": method_name},
            scope=event.scope,
            correlation=_after(event),
        )

    def _observe_sync(
        self,
        method_name: str,
        kind: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
    ) -> Any:
        start = self.adapter.publish(
            kind=kind,
            phase="start",
            payload=_call_payload(method_name, args, kwargs),
            correlation=_correlation(method_name),
        )
        method = getattr(self.__wrapped__, method_name)
        try:
            result = method(*args, **kwargs)
        except BaseException as exc:
            self._publish_error(kind, start, exc)
            raise
        self.adapter.publish(
            kind=kind,
            phase="complete",
            payload={"method": method_name, "result": result},
            scope=start.scope,
            correlation=_after(start),
        )
        return result

    async def _observe_async(
        self,
        method_name: str,
        kind: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
    ) -> Any:
        start = await self.adapter.emit(
            kind=kind,
            phase="start",
            payload=_call_payload(method_name, args, kwargs),
            correlation=_correlation(method_name),
        )
        method = getattr(self.__wrapped__, method_name)
        try:
            result = await method(*args, **kwargs)
        except asyncio.CancelledError:
            self._publish_cancelled(kind, start)
            raise
        except BaseException as exc:
            self._publish_error(kind, start, exc)
            raise
        await self.adapter.emit(
            kind=kind,
            phase="complete",
            payload={"method": method_name, "result": result},
            scope=start.scope,
            correlation=_after(start),
        )
        return result

    def _publish_error(
        self,
        kind: str,
        event: CanonicalEvent,
        error: BaseException,
    ) -> None:
        self.adapter.publish(
            kind=_error_kind(kind, error),
            phase="error",
            payload={"error": error},
            scope=event.scope,
            correlation=_after(event),
        )

    def _publish_cancelled(self, kind: str, event: CanonicalEvent) -> None:
        self.adapter.publish(
            kind=kind,
            phase="cancelled",
            scope=event.scope,
            correlation=_after(event),
        )


async def _apply_async_decision(
    adapter: BaseAdapter,
    event: CanonicalEvent,
    decision: Decision,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    operation: str,
    replacement: Callable[
        [tuple[Any, ...], dict[str, Any], Any],
        tuple[tuple[Any, ...], dict[str, Any]],
    ],
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    if decision.reaction is Reaction.BLOCK:
        await adapter.record_intervention(
            event,
            decision,
            success=True,
            details={"operation": operation, "operation_invoked": False},
        )
        raise OperationBlocked(
            f"blocked {operation}: {decision.reason}",
            event_id=event.event_id,
            details=decision.to_dict(),
        )
    if decision.reaction is Reaction.REPLACE:
        try:
            replaced = replacement(args, kwargs, thaw_json(decision.replacement))
        except BaseException as exc:
            await adapter.record_intervention(
                event,
                decision,
                success=False,
                details={"operation": operation, "operation_invoked": False},
                error=str(exc),
            )
            raise
        await adapter.record_intervention(
            event,
            decision,
            success=True,
            details={"operation": operation, "replacement_applied": True},
        )
        return replaced
    if decision.reaction in {Reaction.ALLOW, Reaction.LOG}:
        await adapter.record_intervention(
            event,
            decision,
            success=True,
            details={"operation": operation, "disposition": "proceed"},
        )
        return args, kwargs
    await adapter.record_intervention(
        event,
        decision,
        success=False,
        details={"operation": operation, "operation_invoked": False},
        error=f"unsupported reaction {decision.reaction.value}",
    )
    raise ProtocolError(f"LangGraph boundary cannot apply reaction {decision.reaction.value!r}")


def _apply_sync_decision(
    adapter: BaseAdapter,
    event: CanonicalEvent,
    decision: Decision,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    operation: str,
    replacement: Callable[
        [tuple[Any, ...], dict[str, Any], Any],
        tuple[tuple[Any, ...], dict[str, Any]],
    ],
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    if decision.reaction is Reaction.BLOCK:
        adapter.record_intervention_sync(
            event,
            decision,
            success=True,
            details={"operation": operation, "operation_invoked": False},
        )
        raise OperationBlocked(
            f"blocked {operation}: {decision.reason}",
            event_id=event.event_id,
            details=decision.to_dict(),
        )
    if decision.reaction is Reaction.REPLACE:
        try:
            replaced = replacement(args, kwargs, thaw_json(decision.replacement))
        except BaseException as exc:
            adapter.record_intervention_sync(
                event,
                decision,
                success=False,
                details={"operation": operation, "operation_invoked": False},
                error=str(exc),
            )
            raise
        adapter.record_intervention_sync(
            event,
            decision,
            success=True,
            details={"operation": operation, "replacement_applied": True},
        )
        return replaced
    if decision.reaction in {Reaction.ALLOW, Reaction.LOG}:
        adapter.record_intervention_sync(
            event,
            decision,
            success=True,
            details={"operation": operation, "disposition": "proceed"},
        )
        return args, kwargs
    adapter.record_intervention_sync(
        event,
        decision,
        success=False,
        details={"operation": operation, "operation_invoked": False},
        error=f"unsupported reaction {decision.reaction.value}",
    )
    raise ProtocolError(f"LangGraph boundary cannot apply reaction {decision.reaction.value!r}")


def _replace_callable_call(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    replacement: Any,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    if isinstance(replacement, Mapping) and ("args" in replacement or "kwargs" in replacement):
        return _call_envelope(args, kwargs, replacement)
    if not isinstance(replacement, Mapping):
        raise ProtocolError(
            "native-tool replacement must be a kwargs mapping or an "
            "{'args': ..., 'kwargs': ...} call envelope"
        )
    return args, dict(replacement)


def _replace_graph_call(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    replacement: Any,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    if isinstance(replacement, Mapping) and ("args" in replacement or "kwargs" in replacement):
        return _call_envelope(args, kwargs, replacement)
    if isinstance(replacement, Mapping) and set(replacement).issubset({"input", "inputs"}):
        replacement = replacement.get("input", replacement.get("inputs"))
    if args:
        return (replacement, *args[1:]), kwargs
    for key in ("input", "inputs"):
        if key in kwargs:
            updated = dict(kwargs)
            updated[key] = replacement
            return args, updated
    return (replacement,), kwargs


def _replace_state_call(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    replacement: Any,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    if isinstance(replacement, Mapping) and ("args" in replacement or "kwargs" in replacement):
        return _call_envelope(args, kwargs, replacement)
    if isinstance(replacement, Mapping) and set(replacement).issubset({"values"}):
        replacement = replacement.get("values")
    if len(args) >= 2:
        return (args[0], replacement, *args[2:]), kwargs
    updated = dict(kwargs)
    updated["values"] = replacement
    return args, updated


def _call_envelope(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    replacement: Mapping[str, Any],
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    raw_args = replacement.get("args", args)
    raw_kwargs = replacement.get("kwargs", kwargs)
    if not isinstance(raw_args, Sequence) or isinstance(
        raw_args,
        str | bytes | bytearray,
    ):
        raise ProtocolError("replacement args must be a sequence")
    if not isinstance(raw_kwargs, Mapping):
        raise ProtocolError("replacement kwargs must be a mapping")
    return tuple(raw_args), dict(raw_kwargs)


def _inject_callback(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    handler: LangGraphCallbackHandler,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    updated_args = args
    updated_kwargs = dict(kwargs)
    if "config" in updated_kwargs:
        updated_kwargs["config"] = _config_with_callback(
            updated_kwargs["config"],
            handler,
        )
    elif len(updated_args) >= 2:
        mutable_args = list(updated_args)
        mutable_args[1] = _config_with_callback(mutable_args[1], handler)
        updated_args = tuple(mutable_args)
    else:
        updated_kwargs["config"] = {"callbacks": [handler]}
    return updated_args, updated_kwargs


def _config_with_callback(
    config: Any,
    handler: LangGraphCallbackHandler,
) -> Mapping[str, Any]:
    if config is None:
        return {"callbacks": [handler]}
    if not isinstance(config, Mapping):
        raise ProtocolError("LangGraph Runnable config must be a mapping or None")
    copied = dict(config)
    existing = copied.get("callbacks")
    if existing is None:
        copied["callbacks"] = [handler]
    elif isinstance(existing, list | tuple):
        copied["callbacks"] = (
            list(existing) if any(item is handler for item in existing) else [*existing, handler]
        )
    elif hasattr(existing, "add_handler"):
        try:
            copy_method = getattr(existing, "copy", None)
            if callable(copy_method):
                manager = copy_method()
            else:
                import copy

                manager = copy.copy(existing)
            manager.add_handler(handler, inherit=True)
        except (AttributeError, TypeError) as exc:
            raise ProtocolError("could not clone the LangChain callback manager") from exc
        copied["callbacks"] = manager
    else:
        raise ProtocolError("Runnable config callbacks must be a callback sequence or manager")
    return copied


def _call_payload(
    method: str,
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
) -> Mapping[str, Any]:
    visible_kwargs = {key: value for key, value in kwargs.items() if key != "config"}
    payload: dict[str, Any] = {
        "method": method,
        "args": args,
        "kwargs": visible_kwargs,
    }
    config = kwargs.get("config")
    if isinstance(config, Mapping):
        payload["configurable"] = config.get("configurable")
        payload["metadata"] = config.get("metadata")
    elif len(args) >= 2 and isinstance(args[1], Mapping):
        payload["configurable"] = args[1].get("configurable")
        payload["metadata"] = args[1].get("metadata")
    return payload


def _callback_scope(
    run_id: Any,
    metadata: Mapping[str, Any] | None,
) -> Scope:
    inherited = current_context().scope
    values = _mapping(metadata)
    configurable = _mapping(values.get("configurable"))
    node = values.get("langgraph_node") or values.get("node")
    checkpoint_ns = configurable.get("checkpoint_ns") or values.get("checkpoint_ns") or ""
    thread_id = configurable.get("thread_id") or values.get("thread_id")
    task_id = (
        configurable.get("__pregel_task_id") or configurable.get("task_id") or values.get("langgraph_task_id")
    )
    path = tuple(part for part in str(checkpoint_ns).split("|") if part)
    return Scope(
        trace_id=str(thread_id) if thread_id is not None else inherited.trace_id,
        run_id=str(run_id),
        path=path or inherited.path,
        node=str(node) if node is not None else inherited.node,
        branch=str(task_id) if task_id is not None else inherited.branch,
    )


def _callback_protocol_ids(
    run_id: Any,
    parent_run_id: Any,
    metadata: Mapping[str, Any] | None,
) -> Mapping[str, Any]:
    values = _mapping(metadata)
    configurable = _mapping(values.get("configurable"))
    identifiers: dict[str, Any] = {"langgraph_run_id": str(run_id)}
    if parent_run_id is not None:
        identifiers["langgraph_parent_run_id"] = str(parent_run_id)
    for output_key, candidates in {
        "langgraph_step": ("langgraph_step",),
        "langgraph_node": ("langgraph_node", "node"),
        "langgraph_triggers": ("langgraph_triggers",),
        "langgraph_checkpoint_ns": ("checkpoint_ns",),
    }.items():
        value = next((values[key] for key in candidates if key in values), None)
        if value is None:
            value = next(
                (configurable[key] for key in candidates if key in configurable),
                None,
            )
        if value is not None:
            identifiers[output_key] = value
    return identifiers


def _chain_kind(
    metadata: Mapping[str, Any] | None,
    parent_run_id: Any,
) -> str:
    values = _mapping(metadata)
    if values.get("langgraph_node") or values.get("node"):
        return "langgraph.node"
    configurable = _mapping(values.get("configurable"))
    checkpoint_ns = values.get("checkpoint_ns") or configurable.get("checkpoint_ns")
    if parent_run_id is not None and checkpoint_ns:
        return "langgraph.subgraph"
    return "langgraph.run"


def _error_kind(kind: str, error: BaseException) -> str:
    return "langgraph.interrupt" if "interrupt" in type(error).__name__.lower() else kind


def _correlation(
    label: str,
    *,
    operation_id: str | None = None,
    parent_event_id: str | None = None,
    causal_event_ids: tuple[str, ...] = (),
    protocol_ids: Mapping[str, Any] | None = None,
) -> Correlation:
    identifiers = {"langgraph_operation": label, **dict(protocol_ids or {})}
    return Correlation(
        operation_id=operation_id or str(uuid.uuid4()),
        parent_event_id=parent_event_id,
        causal_event_ids=causal_event_ids,
        protocol_ids=identifiers,
    )


def _after(event: CanonicalEvent) -> Correlation:
    return Correlation(
        operation_id=event.correlation.operation_id,
        parent_event_id=event.event_id,
        causal_event_ids=(*event.correlation.causal_event_ids, event.event_id),
        protocol_ids=event.correlation.protocol_ids,
    )


def _child_context(event: CanonicalEvent) -> RuntimeContext:
    return RuntimeContext(scope=event.scope, correlation=_after(event))


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _without_callback_keys(values: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in values.items() if key not in _CALLBACK_KEYS}


__all__ = [
    "LangGraphAdapter",
    "LangGraphCallbackHandler",
    "LangGraphGraphProxy",
]
