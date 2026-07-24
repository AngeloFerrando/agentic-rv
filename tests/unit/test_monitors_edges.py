from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from email.message import Message
from typing import Any

import pytest

from agentic_rv.errors import ProtocolError
from agentic_rv.models import (
    MONITOR_RESULT_SCHEMA,
    CommonVerdict,
    MonitorMode,
    MonitorRequest,
    MonitorResult,
    Reaction,
)
from agentic_rv.monitors import (
    CallableMonitor,
    HTTPMonitor,
    MappingNormalizer,
    MonitorRegistration,
    ThresholdNormalizer,
    coerce_monitor_result,
    strict_common_normalizer,
)


def _request(*, deadline_at: datetime | None = None) -> MonitorRequest:
    return MonitorRequest(
        monitor_id="monitor",
        event_id="event",
        sequence=1,
        observation={"kind": "test"},
        deadline_at=deadline_at,
    )


class _FakeResponse:
    def __init__(
        self,
        value: object,
        *,
        content_type: str = "application/json",
        raw: bytes | None = None,
    ) -> None:
        self._raw = raw if raw is not None else json.dumps(value).encode()
        self.headers = Message()
        self.headers["content-type"] = content_type

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self, _: int) -> bytes:
        return self._raw


class _FakeOpener:
    def __init__(self, *outcomes: object) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[Any] = []

    def open(self, request: Any, *, timeout: float) -> _FakeResponse:
        assert timeout > 0
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome  # type: ignore[return-value]


def test_strict_common_normalizer_accepts_only_common_domain() -> None:
    assert strict_common_normalizer(CommonVerdict.PERMIT) is CommonVerdict.PERMIT
    assert strict_common_normalizer("reject") is CommonVerdict.REJECT
    with pytest.raises(ValueError, match="no normalization configured"):
        strict_common_normalizer("native-safe")
    with pytest.raises(ValueError, match="no normalization configured"):
        strict_common_normalizer(1)


def test_mapping_and_threshold_normalizers_cover_all_outcomes() -> None:
    mapping = MappingNormalizer.from_mapping(
        {
            "safe": CommonVerdict.PERMIT,
            "unsafe": "reject",
        }
    )
    assert mapping("safe") is CommonVerdict.PERMIT
    assert mapping("unsafe") is CommonVerdict.REJECT
    with pytest.raises(ValueError, match="no configured mapping"):
        mapping("unknown")

    with pytest.raises(ValueError, match="must not exceed"):
        ThresholdNormalizer(reject_at=0.5, inconclusive_at=0.6)
    threshold = ThresholdNormalizer(reject_at=0.8, inconclusive_at=0.4)
    assert threshold(0.2) is CommonVerdict.PERMIT
    assert threshold(0.4) is CommonVerdict.INCONCLUSIVE
    assert threshold(0.8) is CommonVerdict.REJECT
    with pytest.raises(ValueError, match="expected numeric"):
        threshold(False)


def _registration(**changes: object) -> MonitorRegistration:
    values: dict[str, object] = {
        "monitor_id": "monitor",
        "monitor": lambda request: "permit",
        "subscriptions": ("agent.*",),
    }
    values.update(changes)
    return MonitorRegistration(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "changes",
    [
        {"monitor_id": ""},
        {"monitor": object()},
        {"mode": "synchronous"},
        {"allowed_reactions": frozenset({"allow"})},
        {"projection": object()},
        {"subscriptions": ()},
        {"subscriptions": ("",)},
        {"deadline_ms": 0},
        {"queue_size": -1},
    ],
)
def test_monitor_registration_rejects_invalid_capabilities(
    changes: dict[str, object],
) -> None:
    with pytest.raises((TypeError, ValueError)):
        _registration(**changes)


def test_monitor_registration_normalizes_subscriptions_and_matches_globs() -> None:
    registration = _registration(
        subscriptions=["agent.*", "mcp.tool.?"],
        mode=MonitorMode.ASYNCHRONOUS,
        allowed_reactions=frozenset({Reaction.LOG}),
    )

    assert registration.subscriptions == ("agent.*", "mcp.tool.?")
    assert registration.matches("agent.step")
    assert registration.matches("mcp.tool.x")
    assert not registration.matches("mcp.tool.long")


def test_callable_monitor_and_result_coercion() -> None:
    request = _request()
    monitor = CallableMonitor(lambda received: received.event_id)
    result = MonitorResult("permit")

    assert monitor.evaluate(request) == "event"
    assert coerce_monitor_result(None) is None
    assert coerce_monitor_result(result) is result
    assert coerce_monitor_result({"native": True}) == MonitorResult({"native": True})


@pytest.mark.parametrize(
    "factory",
    [
        lambda: HTTPMonitor("ftp://monitor.invalid"),
        lambda: HTTPMonitor("http://monitor.invalid"),
        lambda: HTTPMonitor("https://monitor.invalid", timeout_seconds=0),
        lambda: HTTPMonitor("https://monitor.invalid", retries=-1),
        lambda: HTTPMonitor("https://monitor.invalid", retry_backoff_seconds=-1),
        lambda: HTTPMonitor("https://monitor.invalid", max_response_bytes=0),
    ],
)
def test_http_monitor_constructor_rejects_unsafe_settings(factory: Any) -> None:
    with pytest.raises(ValueError):
        factory()


def test_http_monitor_defensively_copies_secret_headers() -> None:
    headers = {"authorization": "Bearer secret"}
    monitor = HTTPMonitor("https://monitor.invalid", headers=headers)
    headers["authorization"] = "changed"

    assert monitor.headers["authorization"] == "Bearer secret"
    assert "secret" not in repr(monitor)


@pytest.mark.asyncio
async def test_http_monitor_evaluate_uses_remaining_request_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[float] = []

    def fake_post(
        self: HTTPMonitor,
        payload: object,
        timeout_seconds: float,
    ) -> dict[str, object]:
        seen.append(timeout_seconds)
        return {
            "verdict": "safe",
            "diagnostics": {"score": 1},
            "replacement": {"safe": True},
            "final": False,
        }

    monkeypatch.setattr(HTTPMonitor, "_post", fake_post)
    monitor = HTTPMonitor("https://monitor.invalid", timeout_seconds=30)
    deadline = datetime.now(UTC) + timedelta(seconds=1)

    result = await monitor.evaluate(_request(deadline_at=deadline))

    assert result == MonitorResult(
        verdict="safe",
        diagnostics={"score": 1},
        replacement={"safe": True},
        final=False,
    )
    assert 0 < seen[0] <= 1


@pytest.mark.asyncio
async def test_http_monitor_rejects_expired_request_before_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(*args: object, **kwargs: object) -> object:
        raise AssertionError("transport should not run")

    monkeypatch.setattr(HTTPMonitor, "_post", unexpected)
    monitor = HTTPMonitor("https://monitor.invalid")

    with pytest.raises(TimeoutError, match="already expired"):
        await monitor.evaluate(_request(deadline_at=datetime.now(UTC) - timedelta(seconds=1)))


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (None, None),
        ({}, None),
    ],
)
@pytest.mark.asyncio
async def test_http_monitor_allows_explicit_no_verdict_responses(
    monkeypatch: pytest.MonkeyPatch,
    response: object,
    expected: object,
) -> None:
    monkeypatch.setattr(HTTPMonitor, "_post", lambda *args: response)
    assert await HTTPMonitor("https://monitor.invalid").evaluate(_request()) is expected


@pytest.mark.parametrize(
    ("response", "message"),
    [
        ({"verdict": "permit", "diagnostics": []}, "diagnostics must be an object"),
        ({"verdict": "permit", "final": "false"}, "final must be boolean"),
    ],
)
@pytest.mark.asyncio
async def test_http_monitor_validates_result_fields(
    monkeypatch: pytest.MonkeyPatch,
    response: dict[str, object],
    message: str,
) -> None:
    monkeypatch.setattr(HTTPMonitor, "_post", lambda *args: response)
    with pytest.raises(ProtocolError, match=message):
        await HTTPMonitor("https://monitor.invalid").evaluate(_request())


def test_http_post_builds_bounded_json_request_without_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response_payload = {
        "schema_version": MONITOR_RESULT_SCHEMA,
        "event_id": "event",
        "monitor_id": "monitor",
        "verdict": "permit",
    }
    opener = _FakeOpener(_FakeResponse(response_payload))
    built_handlers: list[object] = []
    monkeypatch.setattr(
        "agentic_rv.monitors.urllib.request.build_opener",
        lambda *handlers: built_handlers.extend(handlers) or opener,
    )
    monkeypatch.setattr(
        "agentic_rv.monitors.ssl._create_unverified_context",
        lambda: "unverified-context",
    )
    monitor = HTTPMonitor(
        "https://monitor.invalid/evaluate",
        headers={"x-token": "secret"},
        verify_tls=False,
    )
    payload = _request().to_dict()

    returned = monitor._post(payload, 1)

    assert returned == response_payload
    assert len(opener.requests) == 1
    request = opener.requests[0]
    assert request.full_url == "https://monitor.invalid/evaluate"
    assert request.method == "POST"
    assert json.loads(request.data) == payload
    assert request.headers["X-token"] == "secret"
    assert len(built_handlers) == 2


def test_http_post_retries_transport_errors_with_bounded_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opener = _FakeOpener(OSError("first"), OSError("second"))
    monkeypatch.setattr(
        "agentic_rv.monitors.urllib.request.build_opener",
        lambda *handlers: opener,
    )
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monitor = HTTPMonitor(
        "https://monitor.invalid",
        retries=1,
        retry_backoff_seconds=0.01,
    )

    with pytest.raises(OSError, match="second"):
        monitor._post(_request().to_dict(), 1)

    assert len(opener.requests) == 2
    assert sleeps and 0 < sleeps[0] <= 0.01


@pytest.mark.parametrize(
    ("response", "message", "max_response_bytes"),
    [
        (_FakeResponse({}, content_type="text/plain"), "content type", 5),
        (
            _FakeResponse({}, raw=b"x" * 10),
            "exceeds configured byte limit",
            5,
        ),
        (_FakeResponse({}, raw=b"[]"), "must be a JSON object", 5),
        (
            _FakeResponse(
                {
                    "schema_version": "future",
                    "event_id": "event",
                    "monitor_id": "monitor",
                }
            ),
            "unsupported schema",
            1024,
        ),
        (
            _FakeResponse(
                {
                    "schema_version": MONITOR_RESULT_SCHEMA,
                    "event_id": "other",
                    "monitor_id": "monitor",
                }
            ),
            "mismatched event_id",
            1024,
        ),
    ],
)
def test_http_post_rejects_adversarial_responses(
    monkeypatch: pytest.MonkeyPatch,
    response: Any,
    message: str,
    max_response_bytes: int,
) -> None:
    monkeypatch.setattr(
        "agentic_rv.monitors.urllib.request.build_opener",
        lambda *handlers: _FakeOpener(response),
    )
    monitor = HTTPMonitor(
        "https://monitor.invalid",
        max_response_bytes=max_response_bytes,
    )

    with pytest.raises(ProtocolError, match=message):
        monitor._post(_request().to_dict(), 1)


def test_http_envelope_checks_both_correlations() -> None:
    request = {"event_id": "event", "monitor_id": "monitor"}
    response = {
        "schema_version": MONITOR_RESULT_SCHEMA,
        "event_id": "event",
        "monitor_id": "other",
    }
    with pytest.raises(ProtocolError, match="mismatched monitor_id"):
        HTTPMonitor._validate_envelope(response, request)
