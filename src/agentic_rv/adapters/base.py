"""Shared event construction and intervention auditing for thin adapters."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agentic_rv.context import current_context
from agentic_rv.models import (
    CanonicalEvent,
    Correlation,
    Decision,
    DecisionPoint,
    EventClassification,
    EventSource,
    InterventionOutcome,
    JSONValue,
    Reaction,
    Scope,
)
from agentic_rv.runtime import Runtime


class BaseAdapter:
    """Property-agnostic convenience base for framework/protocol adapters."""

    adapter_type = "custom"

    def __init__(
        self,
        runtime: Runtime,
        *,
        adapter_id: str | None = None,
        decision_timeout_ms: int = 1000,
    ) -> None:
        if decision_timeout_ms <= 0:
            raise ValueError("decision_timeout_ms must be positive")
        self.runtime = runtime
        self.adapter_id = adapter_id or self.adapter_type
        self.decision_timeout_ms = decision_timeout_ms
        self.source = EventSource(self.adapter_type, self.adapter_id)

    def event(
        self,
        *,
        kind: str,
        phase: str,
        payload: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
        scope: Scope | None = None,
        correlation: Correlation | None = None,
        classification: EventClassification = EventClassification.OBSERVATION,
        posthoc_reactions: frozenset[Reaction] | None = None,
        supported_reactions: frozenset[Reaction] | None = None,
        deadline_ms: int | None = None,
    ) -> CanonicalEvent:
        inherited = current_context()
        resolved_scope = scope or inherited.scope
        resolved_correlation = _merge_correlation(inherited.correlation, correlation)
        decision = None
        if classification is EventClassification.DECISION:
            decision = DecisionPoint(
                supported_reactions=(
                    supported_reactions
                    if supported_reactions is not None
                    else frozenset({Reaction.ALLOW, Reaction.LOG})
                ),
                deadline_ms=(deadline_ms if deadline_ms is not None else self.decision_timeout_ms),
            )
        return CanonicalEvent.create(
            source=self.source,
            kind=kind,
            phase=phase,
            payload=payload,
            metadata=metadata,
            scope=resolved_scope,
            correlation=resolved_correlation,
            posthoc_reactions=posthoc_reactions,
            classification=classification,
            decision=decision,
        )

    def capabilities(self, event: CanonicalEvent) -> frozenset[Reaction]:
        """Return the capabilities advertised in the immutable decision point."""

        if event.decision is None:
            return frozenset({Reaction.LOG, Reaction.ESCALATE})
        return event.decision.supported_reactions

    def after(
        self,
        event: CanonicalEvent,
        *,
        protocol_ids: Mapping[str, Any] | None = None,
    ) -> Correlation:
        """Create correlation for a terminal or child event caused by ``event``.

        The returned value preserves the operation and protocol identifiers,
        names ``event`` as the direct parent, and extends causal ancestry without
        duplicating identifiers.
        """

        merged_protocol_ids = {
            **event.correlation.protocol_ids,
            **(protocol_ids or {}),
        }
        causal_event_ids = tuple(dict.fromkeys((*event.correlation.causal_event_ids, event.event_id)))
        return Correlation(
            operation_id=event.correlation.operation_id,
            parent_event_id=event.event_id,
            causal_event_ids=causal_event_ids,
            protocol_ids=merged_protocol_ids,
        )

    async def emit(
        self,
        *,
        kind: str,
        phase: str,
        payload: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
        scope: Scope | None = None,
        correlation: Correlation | None = None,
    ) -> CanonicalEvent:
        event = self.event(
            kind=kind,
            phase=phase,
            payload=payload,
            metadata=metadata,
            scope=scope,
            correlation=correlation,
        )
        return await self.runtime.observe(event)

    def publish(
        self,
        *,
        kind: str,
        phase: str,
        payload: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
        scope: Scope | None = None,
        correlation: Correlation | None = None,
    ) -> CanonicalEvent:
        """Construct and asynchronously submit an observation callback event."""

        event = self.event(
            kind=kind,
            phase=phase,
            payload=payload,
            metadata=metadata,
            scope=scope,
            correlation=correlation,
        )
        self.runtime.publish(event)
        return event

    async def request_decision(
        self,
        *,
        kind: str,
        phase: str = "before",
        payload: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
        scope: Scope | None = None,
        correlation: Correlation | None = None,
        supported_reactions: frozenset[Reaction],
        deadline_ms: int | None = None,
    ) -> tuple[CanonicalEvent, Decision]:
        event = self.event(
            kind=kind,
            phase=phase,
            payload=payload,
            metadata=metadata,
            scope=scope,
            correlation=correlation,
            classification=EventClassification.DECISION,
            supported_reactions=supported_reactions,
            deadline_ms=deadline_ms,
        )
        return event, await self.runtime.decide(event)

    def request_decision_sync(
        self,
        *,
        kind: str,
        phase: str = "before",
        payload: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
        scope: Scope | None = None,
        correlation: Correlation | None = None,
        supported_reactions: frozenset[Reaction],
        deadline_ms: int | None = None,
    ) -> tuple[CanonicalEvent, Decision]:
        event = self.event(
            kind=kind,
            phase=phase,
            payload=payload,
            metadata=metadata,
            scope=scope,
            correlation=correlation,
            classification=EventClassification.DECISION,
            supported_reactions=supported_reactions,
            deadline_ms=deadline_ms,
        )
        return event, self.runtime.decide_sync(event)

    async def record_intervention(
        self,
        event: CanonicalEvent,
        decision: Decision,
        *,
        success: bool,
        details: Mapping[str, Any] | None = None,
        error: str | None = None,
    ) -> InterventionOutcome:
        outcome = InterventionOutcome(
            event_id=event.event_id,
            reaction=decision.reaction,
            success=success,
            adapter_id=self.adapter_id,
            details=details or {},
            error=error,
        )
        await self.runtime.observe(self._outcome_event(event, outcome))
        return outcome

    def record_intervention_sync(
        self,
        event: CanonicalEvent,
        decision: Decision,
        *,
        success: bool,
        details: Mapping[str, Any] | None = None,
        error: str | None = None,
    ) -> InterventionOutcome:
        outcome = InterventionOutcome(
            event_id=event.event_id,
            reaction=decision.reaction,
            success=success,
            adapter_id=self.adapter_id,
            details=details or {},
            error=error,
        )
        self.runtime.observe_sync(self._outcome_event(event, outcome))
        return outcome

    def _outcome_event(
        self,
        event: CanonicalEvent,
        outcome: InterventionOutcome,
    ) -> CanonicalEvent:
        return CanonicalEvent.create(
            source=self.source,
            kind="runtime.intervention",
            phase="complete" if outcome.success else "error",
            payload=outcome.to_dict(),
            scope=event.scope,
            correlation=self.after(event),
            metadata={"original_kind": event.kind},
        )


def _merge_correlation(
    inherited: Correlation,
    explicit: Correlation | None,
) -> Correlation:
    if explicit is None:
        return inherited
    protocol_ids: dict[str, JSONValue] = {
        **inherited.protocol_ids,
        **explicit.protocol_ids,
    }
    causal = tuple(dict.fromkeys((*inherited.causal_event_ids, *explicit.causal_event_ids)))
    return Correlation(
        operation_id=explicit.operation_id or inherited.operation_id,
        parent_event_id=explicit.parent_event_id or inherited.parent_event_id,
        causal_event_ids=causal,
        protocol_ids=protocol_ids,
    )
