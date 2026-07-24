"""Agent2Agent client adapter with proxy and official interceptor surfaces.

The implementation is version-tolerant and SDK-optional.  It recognizes the
stable A2A client operation names used by the 0.3 and 1.x Python SDKs, but it
does not import or subclass their concrete types.  This keeps the package
importable in deployments that do not use A2A and permits compatible custom
clients.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from agentic_rv.adapters.base import BaseAdapter
from agentic_rv.context import RuntimeContext, bind_context
from agentic_rv.errors import OperationBlocked, ProtocolError
from agentic_rv.models import (
    CanonicalEvent,
    Correlation,
    Decision,
    Reaction,
    thaw_json,
)
from agentic_rv.runtime import Runtime

T = TypeVar("T")

_CONTROL_REACTIONS = frozenset({Reaction.ALLOW, Reaction.LOG, Reaction.BLOCK, Reaction.REPLACE})
_METHOD_KINDS = {
    # Public/extended agent-card discovery.
    "get_agent_card": "a2a.discovery",
    "resolve_agent_card": "a2a.discovery",
    "get_card": "a2a.discovery",
    "get_extended_agent_card": "a2a.discovery",
    # 0.3 and 1.x message operations.
    "send_message": "a2a.message",
    "send_message_streaming": "a2a.message",
    "send_streaming_message": "a2a.message",
    "send_task": "a2a.message",
    "send_task_streaming": "a2a.message",
    # Task observation and subscription.
    "get_task": "a2a.task",
    "list_tasks": "a2a.task",
    "subscribe": "a2a.task",
    "resubscribe": "a2a.task",
    "get_task_status": "a2a.task",
    # Task control.
    "cancel_task": "a2a.cancel",
}
_STREAM_METHODS = {
    "send_message",
    "send_message_streaming",
    "send_streaming_message",
    "send_task_streaming",
    "subscribe",
    "resubscribe",
}
_NESTED_FIELDS = (
    "message",
    "task",
    "params",
    "result",
    "status_update",
    "statusUpdate",
    "artifact_update",
    "artifactUpdate",
)


class A2AAdapter(BaseAdapter):
    """Monitor official or structurally compatible A2A clients.

    Passive mode never modifies calls.  Interposing mode creates a decision
    before discovery, message, task, and cancellation requests.  Request
    replacement accepts a direct replacement request,
    ``{"request": replacement}``, or the generic
    ``{"args": [...], "kwargs": {...}}`` call envelope.
    """

    adapter_type = "a2a"

    def __init__(
        self,
        runtime: Runtime,
        *,
        adapter_id: str | None = None,
        decision_timeout_ms: int = 1000,
        interpose: bool = True,
        mode: str | None = None,
    ) -> None:
        super().__init__(
            runtime,
            adapter_id=adapter_id,
            decision_timeout_ms=decision_timeout_ms,
        )
        self.interpose = _resolve_mode(interpose, mode)
        self.mode = "interposing" if self.interpose else "passive"

    def wrap_client(
        self,
        client: T,
        *,
        interpose: bool | None = None,
    ) -> A2AClientProxy[T]:
        """Return a client proxy covering stable A2A operation names."""

        return A2AClientProxy(
            client,
            self,
            interpose=self.interpose if interpose is None else interpose,
        )

    def wrap(
        self,
        client: T,
        *,
        interpose: bool | None = None,
    ) -> A2AClientProxy[T]:
        """Alias for :meth:`wrap_client`."""

        return self.wrap_client(client, interpose=interpose)

    def interceptor(
        self,
        *,
        interpose: bool | None = None,
    ) -> A2AClientInterceptor:
        """Return a duck-typed official ``ClientCallInterceptor``."""

        return A2AClientInterceptor(
            self,
            interpose=self.interpose if interpose is None else interpose,
        )

    def install_interceptor(
        self,
        client: T,
        *,
        interpose: bool | None = None,
    ) -> A2AClientInterceptor:
        """Append an interceptor to an SDK client exposing ``_interceptors``.

        This helper is explicit because it mutates the supplied client.  Prefer
        passing :meth:`interceptor` to the official client factory when that is
        possible.
        """

        interceptors = getattr(client, "_interceptors", None)
        if not isinstance(interceptors, list):
            raise ProtocolError(
                "A2A client does not expose a mutable interceptor list; "
                "pass adapter.interceptor() when constructing the client"
            )
        interceptor = self.interceptor(interpose=interpose)
        interceptors.append(interceptor)
        return interceptor


class A2AClientProxy(Generic[T]):
    """Transparent A2A client proxy supporting coroutine and stream methods."""

    def __init__(
        self,
        client: T,
        adapter: A2AAdapter,
        *,
        interpose: bool,
    ) -> None:
        self.__wrapped__ = client
        self.adapter = adapter
        self.interpose = interpose

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__wrapped__, name)

    async def __aenter__(self) -> A2AClientProxy[T]:
        enter = getattr(self.__wrapped__, "__aenter__", None)
        if enter is not None:
            entered = enter()
            if inspect.isawaitable(entered):
                entered = await entered
            if entered is not None and entered is not self.__wrapped__:
                self.__wrapped__ = entered
        return self

    async def __aexit__(self, *args: Any, **kwargs: Any) -> Any:
        wrapped: Any = self.__wrapped__
        exit_method = wrapped.__aexit__
        result = exit_method(*args, **kwargs)
        return await result if inspect.isawaitable(result) else result

    async def close(self, *args: Any, **kwargs: Any) -> Any:
        wrapped: Any = self.__wrapped__
        method = wrapped.close
        result = method(*args, **kwargs)
        return await result if inspect.isawaitable(result) else result

    def send_message(self, *args: Any, **kwargs: Any) -> Any:
        return self._dispatch("send_message", args, kwargs)

    def send_message_streaming(self, *args: Any, **kwargs: Any) -> Any:
        return self._dispatch("send_message_streaming", args, kwargs)

    def send_streaming_message(self, *args: Any, **kwargs: Any) -> Any:
        return self._dispatch("send_streaming_message", args, kwargs)

    def send_task(self, *args: Any, **kwargs: Any) -> Any:
        return self._dispatch("send_task", args, kwargs)

    def send_task_streaming(self, *args: Any, **kwargs: Any) -> Any:
        return self._dispatch("send_task_streaming", args, kwargs)

    def subscribe(self, *args: Any, **kwargs: Any) -> Any:
        return self._dispatch("subscribe", args, kwargs)

    def resubscribe(self, *args: Any, **kwargs: Any) -> Any:
        return self._dispatch("resubscribe", args, kwargs)

    async def get_agent_card(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("get_agent_card", args, kwargs)

    async def resolve_agent_card(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("resolve_agent_card", args, kwargs)

    async def get_card(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("get_card", args, kwargs)

    async def get_extended_agent_card(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("get_extended_agent_card", args, kwargs)

    async def get_task(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("get_task", args, kwargs)

    async def list_tasks(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("list_tasks", args, kwargs)

    async def get_task_status(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("get_task_status", args, kwargs)

    async def cancel_task(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("cancel_task", args, kwargs)

    def _dispatch(
        self,
        method_name: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
    ) -> Any:
        method = getattr(self.__wrapped__, method_name)
        if inspect.isasyncgenfunction(method):
            return self._stream(method_name, args, kwargs)
        return self._call(method_name, args, kwargs)

    async def _call(
        self,
        method_name: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
    ) -> Any:
        kind = _kind_for(method_name)
        event, call_args, call_kwargs = await _begin(
            self.adapter,
            kind,
            method_name,
            args,
            dict(kwargs),
            interpose=self.interpose,
        )
        method = getattr(self.__wrapped__, method_name)
        try:
            with bind_context(_child_context(event)):
                result = method(*call_args, **call_kwargs)
                if inspect.isawaitable(result):
                    result = await result
        except (asyncio.CancelledError, GeneratorExit):
            _publish_failure(
                self.adapter,
                event,
                method_name,
                kind,
                cancelled=True,
            )
            raise
        except BaseException as exc:
            _publish_failure(
                self.adapter,
                event,
                method_name,
                kind,
                error=exc,
            )
            raise
        await _complete(
            self.adapter,
            event,
            method_name,
            kind,
            result,
            phase="complete",
        )
        return result

    async def _stream(
        self,
        method_name: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
    ) -> AsyncIterator[Any]:
        kind = _kind_for(method_name)
        event, call_args, call_kwargs = await _begin(
            self.adapter,
            kind,
            method_name,
            args,
            dict(kwargs),
            interpose=self.interpose,
        )
        method = getattr(self.__wrapped__, method_name)
        try:
            with bind_context(_child_context(event)):
                stream = method(*call_args, **call_kwargs)
                if inspect.isawaitable(stream):
                    stream = await stream
                async for item in stream:
                    await _complete(
                        self.adapter,
                        event,
                        method_name,
                        kind,
                        item,
                        phase="update",
                    )
                    yield item
        except (asyncio.CancelledError, GeneratorExit):
            _publish_failure(
                self.adapter,
                event,
                method_name,
                kind,
                cancelled=True,
            )
            raise
        except BaseException as exc:
            _publish_failure(
                self.adapter,
                event,
                method_name,
                kind,
                error=exc,
            )
            raise
        await self.adapter.emit(
            kind=kind,
            phase="complete",
            payload={"method": method_name},
            scope=event.scope,
            correlation=_after(event),
        )


@dataclass(frozen=True, slots=True)
class _PendingCall:
    event: CanonicalEvent
    method: str
    kind: str


class A2AClientInterceptor:
    """Duck-typed official ``ClientCallInterceptor`` implementation.

    The current official interceptor contract calls ``before(BeforeArgs)`` and
    ``after(AfterArgs)``.  The adapter reads and, for an authorized replacement,
    writes only ``args.input``.  It does not rely on private SDK types.

    The official SDK does not invoke ``after`` for transport exceptions or
    expose an end-of-stream callback.  Use :class:`A2AClientProxy` when complete
    failure, cancellation, and stream-lifecycle coverage is required.
    """

    def __init__(self, adapter: A2AAdapter, *, interpose: bool) -> None:
        self.adapter = adapter
        self.interpose = interpose
        self._pending: contextvars.ContextVar[_PendingCall | None] = contextvars.ContextVar(
            f"agentic_rv_a2a_pending_{id(self)}",
            default=None,
        )

    async def before(self, args: Any) -> None:
        method = str(getattr(args, "method", "unknown"))
        kind = _kind_for(method)
        request = getattr(args, "input", None)
        card = getattr(args, "agent_card", None)
        event, call_args, _call_kwargs = await _begin(
            self.adapter,
            kind,
            method,
            (request,),
            {},
            interpose=self.interpose,
            extra_payload={"agent_card": card},
            interceptor_only=True,
        )
        if self.interpose:
            args.input = call_args[0]
        self._pending.set(_PendingCall(event, method, kind))

    async def after(self, args: Any) -> None:
        pending = self._pending.get()
        method = str(getattr(args, "method", "unknown"))
        result = getattr(args, "result", None)
        if pending is None or pending.method != method:
            # This is possible when another interceptor supplies an early
            # response before this interceptor's ``before`` was run.
            event = await self.adapter.emit(
                kind=_kind_for(method),
                phase="before",
                payload={"method": method, "interceptor_after_only": True},
                correlation=_a2a_correlation(method, result),
            )
            pending = _PendingCall(event, method, _kind_for(method))
        await _complete(
            self.adapter,
            pending.event,
            pending.method,
            pending.kind,
            result,
            phase=("update" if pending.method in _STREAM_METHODS else "complete"),
        )
        if pending.method not in _STREAM_METHODS:
            self._pending.set(None)


async def _begin(
    adapter: A2AAdapter,
    kind: str,
    method: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    interpose: bool,
    extra_payload: Mapping[str, Any] | None = None,
    interceptor_only: bool = False,
) -> tuple[CanonicalEvent, tuple[Any, ...], dict[str, Any]]:
    payload = {
        "method": method,
        "request": _request_value(args, kwargs),
        "call": {"args": args, "kwargs": kwargs},
        **dict(extra_payload or {}),
    }
    correlation = _a2a_correlation(method, *args, kwargs)
    if not interpose:
        event = await adapter.emit(
            kind=kind,
            phase="before",
            payload=payload,
            correlation=correlation,
        )
        return event, args, kwargs
    event, decision = await adapter.request_decision(
        kind=kind,
        payload=payload,
        correlation=correlation,
        supported_reactions=_CONTROL_REACTIONS,
    )
    call_args, call_kwargs = await _apply_decision(
        adapter,
        event,
        decision,
        args,
        kwargs,
        operation=method,
        interceptor_only=interceptor_only,
    )
    return event, call_args, call_kwargs


async def _apply_decision(
    adapter: A2AAdapter,
    event: CanonicalEvent,
    decision: Decision,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    operation: str,
    interceptor_only: bool = False,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    if decision.reaction is Reaction.BLOCK:
        await adapter.record_intervention(
            event,
            decision,
            success=True,
            details={"operation": operation, "request_dispatched": False},
        )
        raise OperationBlocked(
            f"blocked A2A {operation}: {decision.reason}",
            event_id=event.event_id,
            details=decision.to_dict(),
        )
    if decision.reaction is Reaction.REPLACE:
        try:
            call = _replace_request_call(
                args,
                kwargs,
                thaw_json(decision.replacement),
            )
            if interceptor_only and (len(call[0]) != 1 or call[1]):
                raise ProtocolError("A2A interceptor replacement must produce exactly one request")
        except BaseException as exc:
            await adapter.record_intervention(
                event,
                decision,
                success=False,
                details={"operation": operation, "request_dispatched": False},
                error=str(exc),
            )
            raise
        await adapter.record_intervention(
            event,
            decision,
            success=True,
            details={"operation": operation, "replacement_applied": True},
        )
        return call
    if decision.reaction in {Reaction.ALLOW, Reaction.LOG}:
        await adapter.record_intervention(
            event,
            decision,
            success=True,
            details={"operation": operation, "disposition": "proceed"},
        )
        return args, kwargs
    error = f"A2A boundary cannot apply reaction {decision.reaction.value!r}"
    await adapter.record_intervention(
        event,
        decision,
        success=False,
        details={"operation": operation, "request_dispatched": False},
        error=error,
    )
    raise ProtocolError(error)


async def _complete(
    adapter: A2AAdapter,
    event: CanonicalEvent,
    method: str,
    kind: str,
    result: Any,
    *,
    phase: str,
) -> None:
    await adapter.emit(
        kind=kind,
        phase=phase,
        payload={"method": method, "response": result},
        scope=event.scope,
        correlation=_after(event, result),
    )
    await _emit_facets(adapter, event, method, result)


async def _emit_facets(
    adapter: A2AAdapter,
    event: CanonicalEvent,
    method: str,
    result: Any,
) -> None:
    task = _first_not_none(_get(result, "task"), _task_like(result))
    if task is not None and _kind_for(method) != "a2a.task":
        await adapter.emit(
            kind="a2a.task",
            phase="update",
            payload={"task": task},
            scope=event.scope,
            correlation=_after(event, result),
        )

    status = _first_not_none(
        _get(result, "status"),
        _get(task, "status"),
        _deep_get(result, ("status",)),
    )
    if status is not None:
        await adapter.emit(
            kind="a2a.status",
            phase="update",
            payload={
                "task_id": _task_id(result, method),
                "status": status,
                "state": _get(status, "state"),
            },
            scope=event.scope,
            correlation=_after(event, result),
        )

    artifacts = _first_not_none(
        _get(result, "artifacts"),
        _get(task, "artifacts"),
        _deep_get(result, ("artifact", "artifacts")),
    )
    if artifacts is not None:
        await adapter.emit(
            kind="a2a.artifact",
            phase="produced",
            payload={
                "task_id": _task_id(result, method),
                "artifacts": artifacts,
            },
            scope=event.scope,
            correlation=_after(event, result),
        )


def _publish_failure(
    adapter: A2AAdapter,
    event: CanonicalEvent,
    method: str,
    original_kind: str,
    *,
    error: BaseException | None = None,
    cancelled: bool = False,
) -> None:
    adapter.publish(
        kind="a2a.failure",
        phase="cancelled" if cancelled else "error",
        payload={
            "method": method,
            "original_kind": original_kind,
            "error": error,
        },
        scope=event.scope,
        correlation=_after(event),
    )


def _replace_request_call(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    replacement: Any,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    if isinstance(replacement, Mapping) and ("args" in replacement or "kwargs" in replacement):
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
    if isinstance(replacement, Mapping) and set(replacement).issubset({"request", "context"}):
        request = replacement.get("request")
        updated_args, updated_kwargs = _set_request(args, kwargs, request)
        if "context" in replacement:
            updated_kwargs["context"] = replacement["context"]
        return updated_args, updated_kwargs
    return _set_request(args, kwargs, replacement)


def _set_request(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    request: Any,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    if args:
        return (request, *args[1:]), kwargs
    updated = dict(kwargs)
    updated["request"] = request
    return args, updated


def _request_value(
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
) -> Any:
    if args:
        return args[0]
    for key in ("request", "params", "message", "task_id", "id"):
        if key in kwargs:
            return kwargs[key]
    return None


def _a2a_correlation(method: str, *values: Any) -> Correlation:
    message_id = _first_not_none(*(_deep_get(value, ("message_id", "messageId")) for value in values))
    context_id = _first_not_none(*(_deep_get(value, ("context_id", "contextId")) for value in values))
    task_id = _first_not_none(*(_task_id(value, method) for value in values))
    protocol_ids: dict[str, Any] = {"a2a_method": method}
    if message_id is not None:
        protocol_ids["a2a_message_id"] = str(message_id)
    if context_id is not None:
        protocol_ids["a2a_context_id"] = str(context_id)
    if task_id is not None:
        protocol_ids["a2a_task_id"] = str(task_id)
    operation_id = str(message_id or task_id or context_id or uuid.uuid4())
    return Correlation(operation_id=operation_id, protocol_ids=protocol_ids)


def _after(event: CanonicalEvent, *values: Any) -> Correlation:
    identifiers = dict(event.correlation.protocol_ids)
    for value in values:
        found = _a2a_correlation(
            str(identifiers.get("a2a_method", "response")),
            value,
        )
        identifiers.update(found.protocol_ids)
    return Correlation(
        operation_id=event.correlation.operation_id,
        parent_event_id=event.event_id,
        causal_event_ids=(*event.correlation.causal_event_ids, event.event_id),
        protocol_ids=identifiers,
    )


def _child_context(event: CanonicalEvent) -> RuntimeContext:
    return RuntimeContext(scope=event.scope, correlation=_after(event))


def _task_id(value: Any, method: str) -> Any:
    explicit = _deep_get(value, ("task_id", "taskId"))
    if explicit is not None:
        return explicit
    if "task" in method or method in {"subscribe", "resubscribe"}:
        return _deep_get(value, ("id",))
    task = _get(value, "task")
    return _get(task, "id") if task is not None else None


def _task_like(value: Any) -> Any:
    if value is None:
        return None
    if _get(value, "status") is not None and (
        _get(value, "id") is not None or _get(value, "task_id", "taskId") is not None
    ):
        return value
    return None


def _deep_get(value: Any, names: tuple[str, ...], depth: int = 3) -> Any:
    if value is None or depth < 0:
        return None
    direct = _get(value, *names)
    if direct is not None:
        return direct
    for field in _NESTED_FIELDS:
        nested = _get(value, field)
        if nested is None or nested is value:
            continue
        found = _deep_get(nested, names, depth - 1)
        if found is not None:
            return found
    return None


def _get(value: Any, *names: str) -> Any:
    if isinstance(value, Mapping):
        for name in names:
            if name in value:
                return value[name]
        return None
    has_field = getattr(value, "HasField", None)
    for name in names:
        if hasattr(value, name):
            if callable(has_field):
                try:
                    if not has_field(name):
                        continue
                except (TypeError, ValueError):
                    # Repeated and scalar proto3 fields do not always expose
                    # presence; their value is still safe to inspect.
                    pass
            return getattr(value, name)
    return None


def _first_not_none(*values: Any) -> Any:
    return next((value for value in values if value is not None), None)


def _kind_for(method: str) -> str:
    return _METHOD_KINDS.get(method, "a2a.task")


def _resolve_mode(interpose: bool, mode: str | None) -> bool:
    if mode is None:
        return bool(interpose)
    normalized = mode.strip().lower().replace("-", "_")
    if normalized in {"interpose", "interposing", "enforce", "enforcing"}:
        return True
    if normalized in {"passive", "observe", "observation"}:
        return False
    raise ValueError("mode must be 'interposing' or 'passive'")


A2AInterceptor = A2AClientInterceptor

__all__ = [
    "A2AAdapter",
    "A2AClientInterceptor",
    "A2AClientProxy",
    "A2AInterceptor",
]
