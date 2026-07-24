from __future__ import annotations

import threading
from typing import Any

import pytest

from agentic_rv.config import DEPLOYMENT_SCHEMA, RuntimeSpec
from agentic_rv.deployment import Deployment
from agentic_rv.errors import ConfigurationError
from agentic_rv.models import CanonicalEvent, Decision, EventSource, Reaction

HANDLED: list[tuple[CanonicalEvent, Decision, int]] = []


def rejecting_factory() -> Any:
    return lambda request: "reject"


def advisory_handler(event: CanonicalEvent, decision: Decision) -> None:
    HANDLED.append((event, decision, threading.get_ident()))


def bad_advisory_handler(event: CanonicalEvent) -> None:
    return None


def test_posthoc_policy_and_advisory_handler_parse_and_round_trip() -> None:
    deployment = Deployment.from_spec(
        {
            "schema_version": DEPLOYMENT_SCHEMA,
            "runtime": {
                "advisory_handler": ("tests.unit.test_deployment_advisory:advisory_handler"),
                "policy": {
                    "posthoc_reject_reaction": "compensate",
                    "posthoc_error_reaction": "pause",
                },
            },
        }
    )

    runtime_spec = deployment.spec.runtime
    assert runtime_spec.advisory_handler == ("tests.unit.test_deployment_advisory:advisory_handler")
    assert runtime_spec.policy.posthoc_reject_reaction is Reaction.COMPENSATE
    assert runtime_spec.policy.posthoc_error_reaction is Reaction.PAUSE
    assert runtime_spec.policy.runtime_config().posthoc_reject_reaction is (Reaction.COMPENSATE)
    assert runtime_spec.to_dict() == {
        "trace": {
            "enabled": False,
            "flush_each_record": True,
        },
        "policy": {
            "strategy": "deny_overrides",
            "failure_mode": "closed",
            "reject_reaction": "block",
            "optional_reject_reaction": "log",
            "observe_reaction": "log",
            "permit_reaction": "allow",
            "unsupported_fallback": "escalate",
            "posthoc_reject_reaction": "compensate",
            "posthoc_error_reaction": "pause",
            "allow_replacement_proposals": False,
        },
        "advisory_handler": ("tests.unit.test_deployment_advisory:advisory_handler"),
    }


@pytest.mark.parametrize(
    ("runtime", "expected"),
    [
        (
            {"advisory_handler": ""},
            r"runtime\.advisory_handler: must not be empty",
        ),
        (
            {"policy": {"posthoc_reject_reaction": "unknown"}},
            r"runtime\.policy\.posthoc_reject_reaction: unknown value",
        ),
        (
            {"policy": {"posthoc_error_reaction": 1}},
            r"runtime\.policy\.posthoc_error_reaction: expected a string",
        ),
    ],
)
def test_advisory_configuration_validation_paths(
    runtime: dict[str, object],
    expected: str,
) -> None:
    with pytest.raises(ConfigurationError, match=expected):
        Deployment.from_spec(
            {
                "schema_version": DEPLOYMENT_SCHEMA,
                "runtime": runtime,
            }
        )


def test_typed_runtime_rejects_empty_advisory_handler() -> None:
    with pytest.raises(ConfigurationError, match="advisory_handler"):
        RuntimeSpec(advisory_handler=" ")


def test_advisory_handler_import_and_signature_are_preflighted() -> None:
    valid = Deployment.from_spec(
        {
            "schema_version": DEPLOYMENT_SCHEMA,
            "runtime": {"advisory_handler": ("tests.unit.test_deployment_advisory:advisory_handler")},
        }
    )
    report = valid.validate()
    assert report.resolved_imports == ("tests.unit.test_deployment_advisory:advisory_handler",)
    assert valid.runtime.advisory_handler is advisory_handler
    valid.close()

    invalid = Deployment.from_spec(
        {
            "schema_version": DEPLOYMENT_SCHEMA,
            "runtime": {"advisory_handler": ("tests.unit.test_deployment_advisory:bad_advisory_handler")},
        }
    )
    with pytest.raises(
        ConfigurationError,
        match=r"runtime\.advisory_handler: advisory handler must accept 2 positional",
    ):
        invalid.validate()


def test_configured_sync_advisory_handler_runs_off_runtime_loop() -> None:
    HANDLED.clear()
    deployment = Deployment.from_spec(
        {
            "schema_version": DEPLOYMENT_SCHEMA,
            "runtime": {"advisory_handler": ("tests.unit.test_deployment_advisory:advisory_handler")},
            "monitors": [
                {
                    "id": "rejector",
                    "implementation": {
                        "type": "python",
                        "factory": ("tests.unit.test_deployment_advisory:rejecting_factory"),
                    },
                    "subscriptions": ["test.*"],
                }
            ],
        }
    )
    event = CanonicalEvent.create(
        source=EventSource("test", "test"),
        kind="test.event",
        phase="after",
        posthoc_reactions=frozenset({Reaction.LOG, Reaction.ESCALATE}),
    )
    try:
        deployment.runtime.observe_sync(event)
        deployment.runtime.flush_sync()
        runtime_thread = deployment.runtime._loop_thread_id
    finally:
        deployment.close()

    assert len(HANDLED) == 1
    handled_event, decision, handler_thread = HANDLED[0]
    assert handled_event.event_id == event.event_id
    assert decision.reaction is Reaction.ESCALATE
    assert handler_thread != runtime_thread
