"""A minimal adapter for an otherwise unsupported agent framework."""

from __future__ import annotations

from agentic_rv.adapters import BaseAdapter
from agentic_rv.models import Reaction

_CAPABILITIES = frozenset({Reaction.ALLOW, Reaction.LOG, Reaction.BLOCK})


class DemoAdapter(BaseAdapter):
    """Interpose on one hypothetical side-effecting framework operation."""

    adapter_type = "demo"

    def execute(self, action: str) -> bool:
        """Return whether the hypothetical operation was dispatched."""

        event, decision = self.request_decision_sync(
            kind="demo.action",
            payload={"action": action},
            supported_reactions=_CAPABILITIES,
        )
        dispatched = decision.reaction is not Reaction.BLOCK
        self.record_intervention_sync(
            event,
            decision,
            success=True,
            details={"operation_dispatched": dispatched},
        )
        if not dispatched:
            return False

        self.publish(
            kind="demo.action",
            phase="complete",
            payload={"action": action},
            scope=event.scope,
            correlation=self.after(event),
        )
        return True
