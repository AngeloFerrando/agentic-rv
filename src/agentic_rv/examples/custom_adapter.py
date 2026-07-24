"""Minimal custom agent-system adapter used by the executable example."""

from __future__ import annotations

from agentic_rv.adapters.base import BaseAdapter
from agentic_rv.models import Reaction

_CAPABILITIES = frozenset({Reaction.ALLOW, Reaction.LOG, Reaction.BLOCK})


class DemoAdapter(BaseAdapter):
    """Interpose on one hypothetical side effect."""

    adapter_type = "demo"

    def execute(self, action: str) -> bool:
        event, decision = self.request_decision_sync(
            kind="demo.action",
            payload={"action": action},
            supported_reactions=_CAPABILITIES,
        )
        if decision.reaction is Reaction.BLOCK:
            self.record_intervention_sync(
                event,
                decision,
                success=True,
                details={"operation_dispatched": False},
            )
            return False

        self.record_intervention_sync(
            event,
            decision,
            success=True,
            details={"operation_dispatched": True},
        )
        self.publish(
            kind="demo.action",
            phase="complete",
            payload={"action": action},
            scope=event.scope,
            correlation=self.after(event),
        )
        return True
