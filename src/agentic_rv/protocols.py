"""Structural protocols for independently developed monitors and adapters."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any, Protocol, TypeAlias

from agentic_rv.models import (
    CanonicalEvent,
    JSONValue,
    MonitorRequest,
    MonitorResult,
    Reaction,
)

if TYPE_CHECKING:
    from agentic_rv.runtime import Runtime


class Monitor(Protocol):
    """Minimal stateful-oracle protocol.

    ``evaluate`` may be synchronous or asynchronous at runtime. Returning ``None``
    means no verdict for this observation; it is not equivalent to a permit verdict.
    """

    def evaluate(
        self,
        request: MonitorRequest,
    ) -> MonitorResult | JSONValue | Awaitable[MonitorResult | JSONValue | None] | None:
        """Consume one ordered observation and optionally return a native verdict."""


Projection: TypeAlias = Callable[[CanonicalEvent], Mapping[str, JSONValue] | None]
Abstraction: TypeAlias = Callable[[Mapping[str, JSONValue]], JSONValue | None]
VerdictNormalizer: TypeAlias = Callable[[JSONValue], Any]


class SystemAdapter(Protocol):
    """Common surface of framework and protocol adapters.

    Concrete intervention methods are deliberately boundary-specific: a tool
    wrapper, protocol client proxy, and graph callback cannot share one honest
    generic ``apply`` signature. ``adapter_id`` and ``adapter_type`` are
    non-empty canonical source labels, ``runtime`` is the exact shared runtime
    injected by :class:`~agentic_rv.deployment.Deployment`, and
    :meth:`capabilities` returns only :class:`Reaction` values.
    """

    adapter_id: str
    adapter_type: str
    runtime: Runtime

    def capabilities(self, event: CanonicalEvent) -> frozenset[Reaction]:
        """Return reactions that remain enforceable at this observation point."""
