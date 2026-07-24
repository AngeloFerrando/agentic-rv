from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar

import pytest

from agentic_rv.errors import ProtocolError
from agentic_rv.models import MONITOR_RESULT_SCHEMA, MonitorRequest
from agentic_rv.monitors import HTTPMonitor


class Handler(BaseHTTPRequestHandler):
    response_status = 200
    response_headers: ClassVar[dict[str, str]] = {"content-type": "application/json"}
    response_body: bytes = b"{}"
    captured: ClassVar[list[dict[str, Any]]] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", "0"))
        Handler.captured.append(json.loads(self.rfile.read(length)))
        self.send_response(Handler.response_status)
        for name, value in Handler.response_headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(Handler.response_body)

    def log_message(self, *_: Any) -> None:
        return None


@contextmanager
def monitor_server(response: dict[str, Any] | bytes) -> Iterator[str]:
    Handler.captured = []
    Handler.response_status = 200
    Handler.response_headers = {"content-type": "application/json"}
    Handler.response_body = response if isinstance(response, bytes) else json.dumps(response).encode()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.01),
        daemon=True,
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/monitor"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def request(*, deadline_ms: int = 1_000) -> MonitorRequest:
    return MonitorRequest(
        monitor_id="remote",
        event_id="event-1",
        sequence=1,
        observation={"risk": 0.1},
        deadline_at=datetime.now(UTC) + timedelta(milliseconds=deadline_ms),
    )


def response(**updates: Any) -> dict[str, Any]:
    value = {
        "schema_version": MONITOR_RESULT_SCHEMA,
        "monitor_id": "remote",
        "event_id": "event-1",
        "verdict": "safe",
        "diagnostics": {"backend": "stub"},
        "final": False,
    }
    value.update(updates)
    return value


def test_http_monitor_uses_versioned_correlated_protocol() -> None:
    with monitor_server(response()) as url:
        monitor = HTTPMonitor(url, allow_insecure_http=True)
        result = asyncio.run(monitor.evaluate(request()))

    assert result is not None
    assert result.verdict == "safe"
    assert result.final is False
    assert Handler.captured[0]["schema_version"] == "agentic-rv.monitor-request/v1"
    assert Handler.captured[0]["observation"] == {"risk": 0.1}


def test_http_monitor_accepts_the_explicit_no_verdict_envelope() -> None:
    payload = {
        "schema_version": MONITOR_RESULT_SCHEMA,
        "monitor_id": "remote",
        "event_id": "event-1",
    }
    with monitor_server(payload) as url:
        monitor = HTTPMonitor(url, allow_insecure_http=True)
        result = asyncio.run(monitor.evaluate(request()))

    assert result is None


def test_explicit_json_null_is_a_native_verdict_not_no_verdict() -> None:
    with monitor_server(response(verdict=None)) as url:
        monitor = HTTPMonitor(url, allow_insecure_http=True)
        result = asyncio.run(monitor.evaluate(request()))

    assert result is not None
    assert result.verdict is None


def test_plain_http_requires_explicit_insecure_opt_in() -> None:
    with pytest.raises(ValueError, match="allow_insecure_http"):
        HTTPMonitor("http://monitor.example")


def test_credentials_are_not_exposed_by_repr() -> None:
    monitor = HTTPMonitor(
        "https://monitor.example",
        headers={"authorization": "Bearer top-secret"},
    )

    assert "top-secret" not in repr(monitor)


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (response(event_id="other"), "mismatched event_id"),
        (response(final="false"), "final must be boolean"),
        (response(diagnostics=[]), "diagnostics must be an object"),
        (response(status="returned"), "unsupported field.*'status'"),
        (response(native_verdict="safe"), "unsupported field.*'native_verdict'"),
        (
            {
                "schema_version": MONITOR_RESULT_SCHEMA,
                "monitor_id": "remote",
                "event_id": "event-1",
                "diagnostics": {},
            },
            "no-verdict response cannot contain result field.*'diagnostics'",
        ),
        (
            {
                "schema_version": MONITOR_RESULT_SCHEMA,
                "event_id": "event-1",
            },
            "missing required field.*'monitor_id'",
        ),
        (
            {"event_id": "event-1", "monitor_id": "remote", "verdict": "safe"},
            "missing required field.*'schema_version'",
        ),
    ],
)
def test_http_monitor_rejects_malformed_responses(
    payload: dict[str, Any],
    error: str,
) -> None:
    with monitor_server(payload) as url:
        monitor = HTTPMonitor(url, allow_insecure_http=True)
        with pytest.raises(ProtocolError, match=error):
            asyncio.run(monitor.evaluate(request()))


def test_http_monitor_caps_response_size() -> None:
    with monitor_server(b"{" + b" " * 100 + b"}") as url:
        monitor = HTTPMonitor(
            url,
            allow_insecure_http=True,
            max_response_bytes=32,
        )
        with pytest.raises(ProtocolError, match="byte limit"):
            asyncio.run(monitor.evaluate(request()))


def test_expired_request_never_reaches_network() -> None:
    with monitor_server(response()) as url:
        monitor = HTTPMonitor(url, allow_insecure_http=True)
        expired = MonitorRequest(
            monitor_id="remote",
            event_id="event-1",
            sequence=1,
            observation={},
            deadline_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        with pytest.raises(TimeoutError, match="already expired"):
            asyncio.run(monitor.evaluate(expired))

    assert Handler.captured == []
