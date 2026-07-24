"""Model Context Protocol client-session adapter.

``MCPClientSessionProxy`` is intentionally implemented by duck typing.  It
preserves the wrapped session's arguments, keyword arguments, return objects,
and exceptions without importing the optional ``mcp`` package.  Passive mode
only observes traffic; interposing mode suspends supported requests before any
wire operation and applies allow, block, or replacement decisions.
"""

from __future__ import annotations

import asyncio
import inspect
import uuid
from collections.abc import Callable, Mapping, Sequence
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
_CONTROL_REACTIONS_NO_REPLACE = frozenset({Reaction.ALLOW, Reaction.LOG, Reaction.BLOCK})


class MCPAdapter(BaseAdapter):
    """Instrument an MCP ``ClientSession`` at protocol operation boundaries.

    Args:
        runtime: Shared Agentic-RV runtime.
        adapter_id: Deployment-local source identifier.
        decision_timeout_ms: Maximum online monitor deadline.
        interpose: Whether wrapped calls become decision points.  ``False`` is
            strictly passive and never changes control flow.
        mode: Optional string alias, ``"interposing"`` or ``"passive"``.
            When supplied it determines the mode.
    """

    adapter_type = "mcp"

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

    def wrap_session(
        self,
        session: T,
        *,
        interpose: bool | None = None,
    ) -> MCPClientSessionProxy[T]:
        """Return a transparent client-session proxy."""

        return MCPClientSessionProxy(
            session,
            self,
            interpose=self.interpose if interpose is None else interpose,
        )

    def wrap(
        self,
        session: T,
        *,
        interpose: bool | None = None,
    ) -> MCPClientSessionProxy[T]:
        """Alias for :meth:`wrap_session`."""

        return self.wrap_session(session, interpose=interpose)


class MCPClientSessionProxy(Generic[T]):
    """Official-``ClientSession``-compatible proxy for monitored operations.

    ``initialize``, ``call_tool``, and ``read_resource`` retain their exact
    positional and keyword call shape on allow/passive paths.  Other session
    methods and attributes are delegated unchanged.

    A tool replacement may be its new ``arguments`` mapping, an explicit
    ``{"name": ..., "arguments": ...}`` operation mapping, or the generic
    ``{"args": [...], "kwargs": {...}}`` call envelope.  A resource
    replacement may be a URI or ``{"uri": ...}``.
    """

    def __init__(
        self,
        session: T,
        adapter: MCPAdapter,
        *,
        interpose: bool,
    ) -> None:
        self.__wrapped__ = session
        self.adapter = adapter
        self.interpose = interpose

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__wrapped__, name)

    async def __aenter__(self) -> MCPClientSessionProxy[T]:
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

    async def initialize(self, *args: Any, **kwargs: Any) -> Any:
        result, event = await self._invoke(
            "initialize",
            "mcp.initialize",
            args,
            kwargs,
            replacement=None,
        )
        await self.adapter.emit(
            kind="mcp.capabilities",
            phase="negotiated",
            payload={
                "protocol_version": _get(result, "protocol_version", "protocolVersion"),
                "server_info": _get(result, "server_info", "serverInfo"),
                "capabilities": _get(result, "capabilities"),
                "instructions": _get(result, "instructions"),
            },
            scope=event.scope,
            correlation=_after(event),
        )
        return result

    async def call_tool(self, *args: Any, **kwargs: Any) -> Any:
        result, _ = await self._invoke(
            "call_tool",
            "mcp.tool.call",
            args,
            kwargs,
            replacement=_replace_tool_call,
        )
        return result

    async def read_resource(self, *args: Any, **kwargs: Any) -> Any:
        result, _ = await self._invoke(
            "read_resource",
            "mcp.resource.read",
            args,
            kwargs,
            replacement=_replace_resource_read,
        )
        return result

    async def _invoke(
        self,
        method_name: str,
        kind: str,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
        *,
        replacement: Callable[
            [tuple[Any, ...], dict[str, Any], Any],
            tuple[tuple[Any, ...], dict[str, Any]],
        ]
        | None,
    ) -> tuple[Any, CanonicalEvent]:
        original_kwargs = dict(kwargs)
        correlation = _operation_correlation(method_name, args, original_kwargs)
        payload = _request_payload(method_name, args, original_kwargs)
        if self.interpose:
            event, decision = await self.adapter.request_decision(
                kind=kind,
                payload=payload,
                correlation=correlation,
                supported_reactions=(
                    _CONTROL_REACTIONS if replacement is not None else _CONTROL_REACTIONS_NO_REPLACE
                ),
            )
            call_args, call_kwargs = await _apply_decision(
                self.adapter,
                event,
                decision,
                args,
                original_kwargs,
                operation=method_name,
                replacement=replacement,
            )
        else:
            event = await self.adapter.emit(
                kind=kind,
                phase="before",
                payload=payload,
                correlation=correlation,
            )
            call_args, call_kwargs = args, original_kwargs

        method = getattr(self.__wrapped__, method_name)
        try:
            with bind_context(_child_context(event)):
                result = method(*call_args, **call_kwargs)
                if inspect.isawaitable(result):
                    result = await result
        except asyncio.CancelledError:
            self.adapter.publish(
                kind=kind,
                phase="cancelled",
                payload={"method": method_name},
                scope=event.scope,
                correlation=_after(event),
            )
            raise
        except BaseException as exc:
            self.adapter.publish(
                kind=kind,
                phase="error",
                payload={"method": method_name, "error": exc},
                scope=event.scope,
                correlation=_after(event),
            )
            raise

        protocol_error = _is_protocol_error_result(result)
        await self.adapter.emit(
            kind=kind,
            phase="error" if protocol_error else "complete",
            payload={
                "method": method_name,
                "response": result,
                "protocol_error": protocol_error,
            },
            metadata={"mcp_response": True},
            scope=event.scope,
            correlation=_after(event),
        )
        return result, event


async def _apply_decision(
    adapter: MCPAdapter,
    event: CanonicalEvent,
    decision: Decision,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    operation: str,
    replacement: Callable[
        [tuple[Any, ...], dict[str, Any], Any],
        tuple[tuple[Any, ...], dict[str, Any]],
    ]
    | None,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    if decision.reaction is Reaction.BLOCK:
        await adapter.record_intervention(
            event,
            decision,
            success=True,
            details={
                "operation": operation,
                "wire_request_sent": False,
            },
        )
        raise OperationBlocked(
            f"blocked MCP {operation}: {decision.reason}",
            event_id=event.event_id,
            details=decision.to_dict(),
        )
    if decision.reaction is Reaction.REPLACE:
        if replacement is None:
            error = f"MCP {operation} does not support replacement"
            await adapter.record_intervention(
                event,
                decision,
                success=False,
                details={"operation": operation, "wire_request_sent": False},
                error=error,
            )
            raise ProtocolError(error)
        try:
            call = replacement(args, kwargs, thaw_json(decision.replacement))
        except BaseException as exc:
            await adapter.record_intervention(
                event,
                decision,
                success=False,
                details={"operation": operation, "wire_request_sent": False},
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
    error = f"MCP boundary cannot apply reaction {decision.reaction.value!r}"
    await adapter.record_intervention(
        event,
        decision,
        success=False,
        details={"operation": operation, "wire_request_sent": False},
        error=error,
    )
    raise ProtocolError(error)


def _replace_tool_call(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    replacement: Any,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    if isinstance(replacement, Mapping) and ("args" in replacement or "kwargs" in replacement):
        return _call_envelope(args, kwargs, replacement)

    updated_args = args
    updated_kwargs = dict(kwargs)
    if isinstance(replacement, Mapping) and ("name" in replacement or "arguments" in replacement):
        if "name" in replacement:
            updated_args, updated_kwargs = _set_argument(
                updated_args,
                updated_kwargs,
                position=0,
                name="name",
                value=replacement["name"],
            )
        if "arguments" in replacement:
            updated_args, updated_kwargs = _set_argument(
                updated_args,
                updated_kwargs,
                position=1,
                name="arguments",
                value=replacement["arguments"],
            )
        return updated_args, updated_kwargs

    if not isinstance(replacement, Mapping):
        raise ProtocolError("MCP tool replacement must be an arguments mapping or call envelope")
    return _set_argument(
        updated_args,
        updated_kwargs,
        position=1,
        name="arguments",
        value=dict(replacement),
    )


def _replace_resource_read(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    replacement: Any,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    if isinstance(replacement, Mapping) and ("args" in replacement or "kwargs" in replacement):
        return _call_envelope(args, kwargs, replacement)
    uri = replacement.get("uri") if isinstance(replacement, Mapping) and "uri" in replacement else replacement
    if not isinstance(uri, str):
        raise ProtocolError("MCP resource replacement must provide a string URI")
    return _set_argument(args, kwargs, position=0, name="uri", value=uri)


def _set_argument(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    position: int,
    name: str,
    value: Any,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    if len(args) > position:
        updated_args = list(args)
        updated_args[position] = value
        return tuple(updated_args), kwargs
    updated_kwargs = dict(kwargs)
    updated_kwargs[name] = value
    return args, updated_kwargs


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


def _request_payload(
    method: str,
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
) -> Mapping[str, Any]:
    payload: dict[str, Any] = {
        "method": method,
        "call": {"args": args, "kwargs": kwargs},
    }
    if method == "call_tool":
        payload["name"] = args[0] if args else kwargs.get("name")
        payload["arguments"] = args[1] if len(args) > 1 else kwargs.get("arguments")
    elif method == "read_resource":
        payload["uri"] = args[0] if args else kwargs.get("uri")
    return payload


def _operation_correlation(
    method: str,
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
) -> Correlation:
    protocol_ids: dict[str, Any] = {"mcp_method": method}
    if method == "call_tool":
        name = args[0] if args else kwargs.get("name")
        if name is not None:
            protocol_ids["mcp_tool"] = str(name)
    elif method == "read_resource":
        uri = args[0] if args else kwargs.get("uri")
        if uri is not None:
            protocol_ids["mcp_resource_uri"] = str(uri)

    request_state = kwargs.get("request_state")
    if request_state is not None:
        protocol_ids["mcp_request_state"] = str(request_state)
    meta = kwargs.get("meta")
    progress_token = _get(meta, "progressToken", "progress_token")
    if progress_token is not None:
        protocol_ids["mcp_progress_token"] = progress_token
    operation_id = str(request_state or progress_token or uuid.uuid4())
    return Correlation(
        operation_id=operation_id,
        protocol_ids=protocol_ids,
    )


def _is_protocol_error_result(result: Any) -> bool:
    value = _get(result, "isError", "is_error")
    return bool(value)


def _get(value: Any, *names: str) -> Any:
    if isinstance(value, Mapping):
        for name in names:
            if name in value:
                return value[name]
        return None
    for name in names:
        if hasattr(value, name):
            return getattr(value, name)
    return None


def _after(event: CanonicalEvent) -> Correlation:
    return Correlation(
        operation_id=event.correlation.operation_id,
        parent_event_id=event.event_id,
        causal_event_ids=(*event.correlation.causal_event_ids, event.event_id),
        protocol_ids=event.correlation.protocol_ids,
    )


def _child_context(event: CanonicalEvent) -> RuntimeContext:
    return RuntimeContext(scope=event.scope, correlation=_after(event))


def _resolve_mode(interpose: bool, mode: str | None) -> bool:
    if mode is None:
        return bool(interpose)
    normalized = mode.strip().lower().replace("-", "_")
    if normalized in {"interpose", "interposing", "enforce", "enforcing"}:
        return True
    if normalized in {"passive", "observe", "observation"}:
        return False
    raise ValueError("mode must be 'interposing' or 'passive'")


__all__ = ["MCPAdapter", "MCPClientSessionProxy"]
