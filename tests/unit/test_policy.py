from __future__ import annotations

import itertools
from dataclasses import replace

import pytest

from agentic_rv.errors import ProtocolError
from agentic_rv.models import (
    CanonicalEvent,
    CommonVerdict,
    FailureMode,
    MonitorResponse,
    Reaction,
    ResponseStatus,
)
from agentic_rv.policy import DecisionPolicy, PolicyConfig, PolicyStrategy
from tests.conftest import decision_event


def response(
    monitor_id: str,
    verdict: CommonVerdict,
    *,
    mandatory: bool = True,
    priority: int = 0,
    status: ResponseStatus = ResponseStatus.RETURNED,
    allowed: frozenset[Reaction] | None = None,
) -> MonitorResponse:
    return MonitorResponse(
        event_id="event",
        monitor_id=monitor_id,
        status=status,
        verdict=verdict,
        mandatory=mandatory,
        priority=priority,
        allowed_reactions=allowed or frozenset(Reaction),
    )


def policy_event(**kwargs: object) -> CanonicalEvent:
    return replace(decision_event(**kwargs), event_id="event")


@pytest.mark.parametrize("permutation", tuple(itertools.permutations(("a", "b", "c"))))
def test_deny_overrides_is_arrival_order_independent(permutation: tuple[str, ...]) -> None:
    values = {
        "a": response("a", CommonVerdict.PERMIT),
        "b": response("b", CommonVerdict.REJECT),
        "c": response("c", CommonVerdict.PERMIT, mandatory=False),
    }
    policy = DecisionPolicy()

    decision = policy.select(
        policy_event(),
        [values[item] for item in permutation],
    )

    assert decision.reaction is Reaction.BLOCK
    assert [item.monitor_id for item in decision.responses] == ["a", "b", "c"]


@pytest.mark.parametrize(
    ("failure_mode", "expected"),
    [
        (FailureMode.OPEN, Reaction.ALLOW),
        (FailureMode.CLOSED, Reaction.BLOCK),
        (FailureMode.OBSERVE_ONLY, Reaction.LOG),
    ],
)
def test_failure_policy_is_explicit(failure_mode: FailureMode, expected: Reaction) -> None:
    policy = DecisionPolicy(PolicyConfig(failure_mode=failure_mode))
    failure = response(
        "broken",
        CommonVerdict.ERROR,
        status=ResponseStatus.TIMEOUT,
    )

    assert policy.select(policy_event(), [failure]).reaction is expected


def test_policy_never_selects_unsupported_reaction() -> None:
    event = policy_event(supported=frozenset({Reaction.ALLOW, Reaction.LOG}))
    rejection = response("safety", CommonVerdict.REJECT)

    selected = DecisionPolicy().select(event, [rejection])

    assert selected.reaction is Reaction.LOG
    assert selected.reaction in event.decision.supported_reactions  # type: ignore[union-attr]


def test_monitor_intervention_scope_limits_reaction() -> None:
    rejection = response(
        "advisory",
        CommonVerdict.REJECT,
        allowed=frozenset({Reaction.LOG}),
    )

    assert DecisionPolicy().select(policy_event(), [rejection]).reaction is Reaction.LOG


def test_priority_policy_uses_deterministic_highest_priority() -> None:
    policy = DecisionPolicy(PolicyConfig(strategy=PolicyStrategy.PRIORITY))
    responses = [
        response("lower", CommonVerdict.REJECT, priority=1),
        response("higher", CommonVerdict.PERMIT, priority=10),
    ]

    decision = policy.select(policy_event(), responses)

    assert decision.reaction is Reaction.ALLOW
    assert "higher" in decision.reason


def test_no_applicable_synchronous_monitor_allows() -> None:
    assert DecisionPolicy().select(policy_event(), []).reaction is Reaction.ALLOW


def test_policy_rejects_foreign_and_duplicate_responses() -> None:
    event = policy_event()
    foreign = response("m", CommonVerdict.PERMIT)
    foreign = replace(foreign, event_id="foreign")

    with pytest.raises(ProtocolError, match="responded for event"):
        DecisionPolicy().select(event, [foreign])
    duplicate = response("m", CommonVerdict.PERMIT)
    with pytest.raises(ProtocolError, match="duplicate response"):
        DecisionPolicy().select(event, [duplicate, duplicate])
