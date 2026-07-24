from __future__ import annotations

import pytest

from agentic_rv.examples.monitor_stub import (
    ActionDenylistMonitor,
    create_action_monitor,
)
from agentic_rv.models import MonitorRequest


@pytest.mark.parametrize(
    ("payload", "expected_action"),
    [
        ({"action": "delete"}, "delete"),
        ({"tool": "shell"}, "shell"),
        ({"name": "lookup"}, "lookup"),
        ({"method": "POST"}, "POST"),
        ({"action": 123, "call": {"tool": "nested"}}, "nested"),
        ({"call": {"name": "nested-name"}}, "nested-name"),
        ({"call": {"method": "nested-method"}}, "nested-method"),
        ({"call": "not-an-object"}, None),
        ("not-an-object", None),
    ],
)
def test_action_monitor_extracts_supported_action_shapes(
    payload: object,
    expected_action: str | None,
) -> None:
    monitor = ActionDenylistMonitor(blocked_actions=("delete",))
    request = _request(payload={"payload": payload})

    result = monitor.evaluate(request)

    assert result.diagnostics["action"] == expected_action


def test_action_monitor_rejects_only_blocked_decision_events() -> None:
    monitor = create_action_monitor(blocked_actions=["delete", "shell"])
    monitor.start()

    blocked = monitor.evaluate(
        _request(
            payload={"payload": {"action": "delete"}},
            decision=True,
            offline=True,
        )
    )
    observation = monitor.evaluate(
        _request(
            payload={"payload": {"action": "delete"}},
            decision=False,
        )
    )
    allowed = monitor.evaluate(
        _request(
            payload={"payload": {"action": "read"}},
            decision=True,
        )
    )
    monitor.close()

    assert blocked.verdict == "reject"
    assert blocked.final is True
    assert blocked.diagnostics == {
        "action": "delete",
        "requests_seen": 1,
        "offline": True,
    }
    assert observation.verdict == "permit"
    assert observation.final is False
    assert allowed.verdict == "permit"
    assert allowed.final is False
    assert allowed.diagnostics["requests_seen"] == 3


def test_action_monitor_reset_clears_state_counter() -> None:
    monitor = create_action_monitor(blocked_actions=[])
    monitor.evaluate(_request(payload={}))
    monitor.reset()

    after_reset = monitor.evaluate(_request(payload={}))

    assert after_reset.diagnostics["requests_seen"] == 1


def _request(
    *,
    payload: object,
    decision: bool = False,
    offline: bool = False,
) -> MonitorRequest:
    return MonitorRequest(
        monitor_id="example",
        event_id="event",
        sequence=1,
        observation=payload,
        decision=decision,
        offline=offline,
    )
