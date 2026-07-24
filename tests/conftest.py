from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from agentic_rv.models import (
    CanonicalEvent,
    DecisionPoint,
    EventClassification,
    EventSource,
    Reaction,
)


@pytest.fixture
def observation_event() -> CanonicalEvent:
    return CanonicalEvent.create(
        source=EventSource("test", "test"),
        kind="test.observation",
        phase="after",
        payload={"public": "visible", "secret": "hidden", "nested": {"value": 7}},
    )


def decision_event(
    payload: Mapping[str, Any] | None = None,
    *,
    deadline_ms: int = 500,
    supported: frozenset[Reaction] | None = None,
) -> CanonicalEvent:
    return CanonicalEvent.create(
        source=EventSource("test", "test"),
        kind="test.operation",
        phase="before",
        classification=EventClassification.DECISION,
        decision=DecisionPoint(
            supported_reactions=supported
            or frozenset(
                {
                    Reaction.ALLOW,
                    Reaction.LOG,
                    Reaction.BLOCK,
                    Reaction.ESCALATE,
                }
            ),
            deadline_ms=deadline_ms,
        ),
        payload=payload or {},
    )
