from __future__ import annotations

from typing import Any

import pytest

from agentic_rv.models import LifecycleState
from agentic_rv.monitors import MappingNormalizer, MonitorRegistration
from agentic_rv.runtime import Runtime
from agentic_rv.trace import MemoryAuditWriter


class FailingStartMonitor:
    def __init__(self) -> None:
        self.close_calls = 0

    def start(self) -> None:
        raise RuntimeError("start failed")

    def close(self) -> None:
        self.close_calls += 1

    def evaluate(self, request: Any) -> str:
        return "ok"


class TrackingAudit(MemoryAuditWriter):
    def __init__(self, *, fail_flush: bool = False, fail_close: bool = False) -> None:
        super().__init__()
        self.closed = False
        self.fail_flush = fail_flush
        self.fail_close = fail_close

    def flush(self) -> None:
        if self.fail_flush:
            raise OSError("disk full")

    def close(self) -> None:
        self.closed = True
        if self.fail_close:
            raise OSError("close failed")


def make_registration(monitor: Any) -> MonitorRegistration:
    return MonitorRegistration(
        monitor_id="monitor",
        monitor=monitor,
        subscriptions=("test.*",),
        normalizer=MappingNormalizer.from_mapping({"ok": "permit"}),
    )


def test_startup_failure_can_be_closed_without_leaking_resources() -> None:
    monitor = FailingStartMonitor()
    audit = TrackingAudit()
    runtime = Runtime([make_registration(monitor)], audit_writer=audit)

    with pytest.raises(RuntimeError, match="start failed"):
        runtime.start_sync()
    assert runtime.state is LifecycleState.FAILED
    runtime.close_sync()

    assert runtime.state is LifecycleState.STOPPED
    assert monitor.close_calls == 1
    assert audit.closed


def test_audit_flush_failure_does_not_skip_monitor_or_audit_close(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Monitor:
        closed = False

        def evaluate(self, request: Any) -> str:
            return "ok"

        def close(self) -> None:
            self.closed = True

    monitor = Monitor()
    audit = TrackingAudit(fail_flush=True)
    runtime = Runtime([make_registration(monitor)], audit_writer=audit)
    runtime.start_sync()

    with pytest.raises(ExceptionGroup):
        runtime.close_sync()

    assert monitor.closed
    assert audit.closed
    assert runtime.state is LifecycleState.STOPPED
    assert "audit writer flush failed" in caplog.text


def test_audit_close_failure_is_reported_after_monitor_cleanup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Monitor:
        closed = False

        def evaluate(self, request: Any) -> str:
            return "ok"

        def close(self) -> None:
            self.closed = True

    monitor = Monitor()
    audit = TrackingAudit(fail_close=True)
    runtime = Runtime([make_registration(monitor)], audit_writer=audit)
    runtime.start_sync()

    with pytest.raises(ExceptionGroup):
        runtime.close_sync()

    assert monitor.closed
    assert audit.closed
    assert runtime.state is LifecycleState.STOPPED
    assert "audit writer close failed" in caplog.text


def test_audit_close_failure_before_start_still_makes_runtime_terminal(
    caplog: pytest.LogCaptureFixture,
) -> None:
    audit = TrackingAudit(fail_close=True)
    runtime = Runtime(audit_writer=audit)

    with pytest.raises(OSError, match="close failed"):
        runtime.close_sync()
    runtime.close_sync()

    assert audit.closed
    assert runtime.state is LifecycleState.STOPPED
    assert "audit writer close failed" in caplog.text
