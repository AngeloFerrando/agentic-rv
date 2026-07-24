from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from agentic_rv.errors import ProtocolError
from agentic_rv.models import (
    CanonicalEvent,
    CommonVerdict,
    EventSource,
    FailureMode,
    MonitorResponse,
    Reaction,
    ResponseStatus,
)
from agentic_rv.policy import DecisionPolicy, PolicyConfig, PolicyStrategy
from tests.conftest import decision_event


def _event(
    *,
    supported: frozenset[Reaction] | None = None,
) -> CanonicalEvent:
    return replace(
        decision_event(supported=supported),
        event_id="event",
    )


def _response(
    monitor_id: str,
    verdict: CommonVerdict,
    *,
    mandatory: bool = True,
    priority: int = 0,
    status: ResponseStatus = ResponseStatus.RETURNED,
    allowed: frozenset[Reaction] | None = None,
    replacement: object = None,
) -> MonitorResponse:
    return MonitorResponse(
        event_id="event",
        monitor_id=monitor_id,
        status=status,
        verdict=verdict,
        mandatory=mandatory,
        priority=priority,
        allowed_reactions=allowed if allowed is not None else frozenset(Reaction),
        replacement=replacement,
    )


def test_decision_policy_rejects_observation_events() -> None:
    observation = CanonicalEvent.create(
        source=EventSource("test", "test"),
        kind="test.event",
        phase="after",
    )
    with pytest.raises(ProtocolError, match="observation event"):
        DecisionPolicy().select(observation, [])


@pytest.mark.parametrize(
    ("failure_mode", "expected"),
    [
        (FailureMode.OPEN, Reaction.ALLOW),
        (FailureMode.CLOSED, Reaction.BLOCK),
        (FailureMode.OBSERVE_ONLY, Reaction.LOG),
    ],
)
def test_expired_overall_deadline_uses_failure_policy_even_after_permit(
    failure_mode: FailureMode,
    expected: Reaction,
) -> None:
    policy = DecisionPolicy(PolicyConfig(failure_mode=failure_mode))
    decision = policy.select(
        _event(),
        [_response("monitor", CommonVerdict.PERMIT)],
        deadline_exceeded=True,
    )

    assert decision.reaction is expected
    assert decision.deadline_exceeded
    assert "deadline expired" in decision.reason


def test_unanimous_strategy_applies_failure_policy_to_inconclusive_response() -> None:
    policy = DecisionPolicy(
        PolicyConfig(
            strategy=PolicyStrategy.UNANIMOUS,
            failure_mode=FailureMode.OBSERVE_ONLY,
        )
    )
    decision = policy.select(
        _event(),
        [
            _response("permit", CommonVerdict.PERMIT),
            _response("uncertain", CommonVerdict.INCONCLUSIVE),
        ],
    )

    assert decision.reaction is Reaction.LOG
    assert "mandatory monitor failure" in decision.reason


def test_optional_rejection_and_all_permit_paths() -> None:
    policy = DecisionPolicy()
    optional = policy.select(
        _event(),
        [
            _response("required", CommonVerdict.PERMIT),
            _response("optional", CommonVerdict.REJECT, mandatory=False),
        ],
    )
    permits = policy.select(
        _event(),
        [
            _response("required", CommonVerdict.PERMIT),
            _response("optional", CommonVerdict.PERMIT, mandatory=False),
        ],
    )

    assert optional.reaction is Reaction.LOG
    assert "optional monitor" in optional.reason
    assert permits.reaction is Reaction.ALLOW
    assert "all applicable" in permits.reason


@pytest.mark.parametrize(
    ("response", "failure_mode", "expected_phrase"),
    [
        (
            _response(
                "timeout",
                CommonVerdict.ERROR,
                status=ResponseStatus.TIMEOUT,
            ),
            FailureMode.CLOSED,
            "failed under",
        ),
        (
            _response("optional", CommonVerdict.REJECT, mandatory=False),
            FailureMode.CLOSED,
            "rejected",
        ),
        (
            _response("permit", CommonVerdict.PERMIT),
            FailureMode.CLOSED,
            "permits",
        ),
        (
            _response("uncertain", CommonVerdict.INCONCLUSIVE),
            FailureMode.OPEN,
            "failed under",
        ),
    ],
)
def test_priority_strategy_explains_each_response_class(
    response: MonitorResponse,
    failure_mode: FailureMode,
    expected_phrase: str,
) -> None:
    policy = DecisionPolicy(
        PolicyConfig(
            strategy=PolicyStrategy.PRIORITY,
            failure_mode=failure_mode,
        )
    )
    decision = policy.select(_event(), [response])
    assert expected_phrase in decision.reason


def test_valid_replacement_is_selected_and_validated() -> None:
    calls: list[object] = []

    def validate(event: CanonicalEvent, replacement: object) -> object:
        calls.append((event.event_id, replacement))
        return {"validated": replacement}

    policy = DecisionPolicy(
        PolicyConfig(
            optional_reject_reaction=Reaction.REPLACE,
            allow_replacement_proposals=True,
        ),
        replacement_validator=validate,
    )
    response = _response(
        "rewriter",
        CommonVerdict.REJECT,
        mandatory=False,
        allowed=frozenset({Reaction.REPLACE}),
        replacement={"tool": "safe"},
    )

    decision = policy.select(
        _event(
            supported=frozenset(
                {
                    Reaction.ALLOW,
                    Reaction.LOG,
                    Reaction.BLOCK,
                    Reaction.REPLACE,
                }
            )
        ),
        [response],
    )

    assert decision.reaction is Reaction.REPLACE
    assert decision.replacement == {"validated": {"tool": "safe"}}
    assert calls == [("event", {"tool": "safe"})]


@pytest.mark.parametrize(
    "validator",
    [
        None,
        lambda event, replacement: (_ for _ in ()).throw(ValueError("unsafe replacement")),
    ],
)
def test_unavailable_or_invalid_replacement_falls_back_to_reject(
    validator: Any,
) -> None:
    policy = DecisionPolicy(
        PolicyConfig(
            optional_reject_reaction=Reaction.REPLACE,
            allow_replacement_proposals=True,
        ),
        replacement_validator=validator,
    )
    response = _response(
        "rewriter",
        CommonVerdict.REJECT,
        mandatory=False,
        allowed=frozenset({Reaction.REPLACE, Reaction.BLOCK}),
        replacement={"tool": "unsafe"},
    )

    decision = policy.select(_event(), [response])

    assert decision.reaction is Reaction.BLOCK
    assert decision.replacement is None
    assert "no valid replacement" in decision.reason


@pytest.mark.parametrize(
    ("allowed", "expected"),
    [
        (frozenset({Reaction.REPLACE, Reaction.BLOCK}), Reaction.BLOCK),
        (frozenset({Reaction.REPLACE}), Reaction.LOG),
    ],
)
def test_invalid_replacement_never_returns_replace_without_payload(
    allowed: frozenset[Reaction],
    expected: Reaction,
) -> None:
    policy = DecisionPolicy(
        PolicyConfig(
            reject_reaction=Reaction.REPLACE,
            allow_replacement_proposals=True,
        ),
        replacement_validator=lambda event, replacement: (_ for _ in ()).throw(
            ValueError("unsafe replacement")
        ),
    )
    response = _response(
        "rewriter",
        CommonVerdict.REJECT,
        allowed=allowed,
        replacement={"tool": "unsafe"},
    )

    decision = policy.select(_event(), [response])

    assert decision.reaction is expected
    assert decision.replacement is None
    assert "replacement validation failed" in decision.reason
    assert "no valid replacement" in decision.reason


def test_replacement_requires_monitor_authorization() -> None:
    policy = DecisionPolicy(
        PolicyConfig(
            optional_reject_reaction=Reaction.REPLACE,
            allow_replacement_proposals=True,
        ),
        replacement_validator=lambda event, replacement: replacement,
    )
    response = _response(
        "rewriter",
        CommonVerdict.REJECT,
        mandatory=False,
        allowed=frozenset({Reaction.LOG}),
        replacement={"tool": "safe"},
    )

    assert policy.select(_event(), [response]).reaction is Reaction.LOG


def test_advisory_selection_covers_permit_reject_error_and_fallback() -> None:
    event = CanonicalEvent.create(
        source=EventSource("test", "test"),
        kind="test.event",
        phase="after",
        posthoc_reactions=frozenset({Reaction.LOG, Reaction.ESCALATE, Reaction.COMPENSATE}),
    )
    event = replace(event, event_id="event")
    policy = DecisionPolicy(
        PolicyConfig(
            posthoc_reject_reaction=Reaction.COMPENSATE,
            posthoc_error_reaction=Reaction.ESCALATE,
        )
    )

    assert (
        policy.select_advisory(
            event,
            _response("permit", CommonVerdict.PERMIT),
        )
        is None
    )
    rejected = policy.select_advisory(
        event,
        _response(
            "reject",
            CommonVerdict.REJECT,
            allowed=frozenset({Reaction.COMPENSATE}),
        ),
    )
    errored = policy.select_advisory(
        event,
        _response(
            "error",
            CommonVerdict.ERROR,
            status=ResponseStatus.ERROR,
            allowed=frozenset({Reaction.ESCALATE}),
        ),
    )
    unauthorized = policy.select_advisory(
        event,
        _response(
            "limited",
            CommonVerdict.REJECT,
            allowed=frozenset({Reaction.LOG}),
        ),
    )

    assert rejected is not None and rejected.reaction is Reaction.COMPENSATE
    assert errored is not None and errored.reaction is Reaction.ESCALATE
    assert unauthorized is not None and unauthorized.reaction is Reaction.LOG


@pytest.mark.parametrize(
    ("supported", "expected"),
    [
        (frozenset({Reaction.ALLOW, Reaction.ABORT}), Reaction.ABORT),
        (frozenset({Reaction.ALLOW, Reaction.PAUSE}), Reaction.PAUSE),
        (
            frozenset({Reaction.ALLOW, Reaction.REQUEST_APPROVAL}),
            Reaction.REQUEST_APPROVAL,
        ),
        (frozenset({Reaction.ALLOW, Reaction.ESCALATE}), Reaction.ESCALATE),
        (frozenset({Reaction.ALLOW, Reaction.LOG}), Reaction.LOG),
    ],
)
def test_unsupported_reaction_uses_deterministic_supported_fallback(
    supported: frozenset[Reaction],
    expected: Reaction,
) -> None:
    policy = DecisionPolicy(PolicyConfig(unsupported_fallback=Reaction.ABORT))
    decision = policy.select(
        _event(supported=supported),
        [_response("reject", CommonVerdict.REJECT)],
    )
    assert decision.reaction is expected
