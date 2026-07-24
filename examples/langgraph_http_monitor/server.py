"""Deterministic local implementation of the Agentic-RV HTTP monitor protocol."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

from agentic_rv import MONITOR_REQUEST_SCHEMA, MONITOR_RESULT_SCHEMA


class _MonitorHTTPServer(ThreadingHTTPServer):
    """HTTP server carrying instance-local request state."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), MonitorRequestHandler)
        self.request_log: list[dict[str, Any]] = []
        self.request_log_lock = threading.Lock()

    def record(self, request: dict[str, Any]) -> None:
        with self.request_log_lock:
            self.request_log.append(request)

    def requests(self) -> tuple[dict[str, Any], ...]:
        with self.request_log_lock:
            return tuple(dict(request) for request in self.request_log)


class MonitorRequestHandler(BaseHTTPRequestHandler):
    """Permit ordinary actions and reject ``delete_records``."""

    server_version = "AgenticRVExampleMonitor/1.0"

    def do_POST(self) -> None:
        if self.path != "/monitor":
            self._write_json(
                HTTPStatus.NOT_FOUND,
                {"error": "the monitor endpoint is /monitor"},
            )
            return

        try:
            length = int(self.headers.get("content-length", "0"))
            request = json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError):
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": "invalid JSON request"})
            return
        if not isinstance(request, dict):
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": "request must be a JSON object"})
            return
        if request.get("schema_version") != MONITOR_REQUEST_SCHEMA:
            self._write_json(
                HTTPStatus.BAD_REQUEST,
                {"error": f"expected schema_version {MONITOR_REQUEST_SCHEMA}"},
            )
            return

        server = cast(_MonitorHTTPServer, self.server)
        server.record(request)

        action = _requested_action(request.get("observation"))
        rejected = request.get("decision") is True and action == "delete_records"
        self._write_json(
            HTTPStatus.OK,
            {
                "schema_version": MONITOR_RESULT_SCHEMA,
                "monitor_id": request["monitor_id"],
                "event_id": request["event_id"],
                "verdict": "reject" if rejected else "permit",
                "diagnostics": {
                    "action": action,
                    "decision": request.get("decision"),
                    "service": "local-http-example",
                },
                "final": rejected,
            },
        )

    def _write_json(self, status: HTTPStatus, payload: Mapping[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: Any) -> None:
        """Keep the walkthrough output focused on Agentic-RV."""


@dataclass(frozen=True, slots=True)
class RunningMonitorServer:
    """Read-only view of the server used by the application and tests."""

    _server: _MonitorHTTPServer
    _thread: threading.Thread

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}/monitor"

    @property
    def requests(self) -> tuple[dict[str, Any], ...]:
        return self._server.requests()

    @property
    def is_running(self) -> bool:
        return self._thread.is_alive()


@contextmanager
def local_monitor_server() -> Iterator[RunningMonitorServer]:
    """Run the example monitor on an ephemeral loopback port."""

    server = _MonitorHTTPServer()
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        name="agentic-rv-example-http-monitor",
        daemon=True,
    )
    thread.start()
    running = RunningMonitorServer(server, thread)
    try:
        yield running
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        if thread.is_alive():  # pragma: no cover - defensive cleanup assertion
            raise RuntimeError("local monitor server did not stop")


def _requested_action(observation: Any) -> str | None:
    if not isinstance(observation, Mapping):
        return None
    payload = observation.get("payload")
    if not isinstance(payload, Mapping):
        return None
    call = payload.get("call")
    if not isinstance(call, Mapping):
        return None

    kwargs = call.get("kwargs")
    if isinstance(kwargs, Mapping):
        action = kwargs.get("action")
        if isinstance(action, str):
            return action

    args = call.get("args")
    if isinstance(args, Sequence) and not isinstance(args, str | bytes) and args:
        action = args[0]
        if isinstance(action, str):
            return action
    return None
