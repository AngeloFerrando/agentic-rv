from __future__ import annotations

import concurrent.futures
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import pytest

from agentic_rv.models import CanonicalEvent, Decision, Reaction, thaw_json


@dataclass(frozen=True)
class DecisionSpec:
    reaction: Reaction
    replacement: Any = None
    reason: str = "adapter contract test"


class RecordingRuntime:
    """Small Runtime test double preserving the adapter-facing contract."""

    def __init__(self, decisions: Iterable[DecisionSpec | Reaction] = ()) -> None:
        self.decision_specs = [
            item if isinstance(item, DecisionSpec) else DecisionSpec(item) for item in decisions
        ]
        self.events: list[CanonicalEvent] = []
        self.decision_events: list[CanonicalEvent] = []
        self.published_events: list[CanonicalEvent] = []
        self.observed_events: list[CanonicalEvent] = []

    def _select(self, event: CanonicalEvent) -> Decision:
        self.events.append(event)
        self.decision_events.append(event)
        spec = self.decision_specs.pop(0) if self.decision_specs else DecisionSpec(Reaction.ALLOW)
        return Decision(
            event_id=event.event_id,
            reaction=spec.reaction,
            responses=(),
            reason=spec.reason,
            replacement=spec.replacement,
        )

    async def decide(self, event: CanonicalEvent) -> Decision:
        return self._select(event)

    def decide_sync(self, event: CanonicalEvent) -> Decision:
        return self._select(event)

    async def observe(self, event: CanonicalEvent) -> CanonicalEvent:
        self.events.append(event)
        self.observed_events.append(event)
        return event

    def observe_sync(self, event: CanonicalEvent) -> CanonicalEvent:
        self.events.append(event)
        self.observed_events.append(event)
        return event

    def publish(
        self,
        event: CanonicalEvent,
    ) -> concurrent.futures.Future[CanonicalEvent]:
        self.events.append(event)
        self.published_events.append(event)
        result: concurrent.futures.Future[CanonicalEvent] = concurrent.futures.Future()
        result.set_result(event)
        return result

    def of_kind(self, kind: str) -> list[CanonicalEvent]:
        return [event for event in self.events if event.kind == kind]

    @property
    def interventions(self) -> list[CanonicalEvent]:
        return self.of_kind("runtime.intervention")


def payload(event: CanonicalEvent) -> dict[str, Any]:
    value = thaw_json(event.payload)
    assert isinstance(value, dict)
    return value


@pytest.fixture
def recording_runtime() -> RecordingRuntime:
    return RecordingRuntime()
