from __future__ import annotations

from agentic_rv import Correlation, Runtime
from agentic_rv.adapters import BaseAdapter
from agentic_rv.examples.custom_adapter import DemoAdapter
from agentic_rv.trace import MemoryAuditWriter


def test_base_adapter_after_builds_a_direct_causal_edge() -> None:
    runtime = Runtime()
    adapter = BaseAdapter(runtime)
    try:
        parent = adapter.event(
            kind="custom.action",
            phase="before",
            correlation=Correlation(
                operation_id="operation",
                causal_event_ids=("ancestor",),
                protocol_ids={"request_id": "one"},
            ),
        )

        child = adapter.after(parent, protocol_ids={"task_id": "two"})
    finally:
        runtime.close_sync()

    assert child.operation_id == "operation"
    assert child.parent_event_id == parent.event_id
    assert child.causal_event_ids == ("ancestor", parent.event_id)
    assert child.protocol_ids == {"request_id": "one", "task_id": "two"}


def test_demo_adapter_terminal_event_is_correlated_to_its_decision() -> None:
    audit = MemoryAuditWriter()
    runtime = Runtime(audit_writer=audit)
    adapter = DemoAdapter(runtime)
    try:
        assert adapter.execute("read_database")
        runtime.flush_sync()
    finally:
        runtime.close_sync()

    decision_event = next(
        event for event in audit.events if event.kind == "demo.action" and event.phase == "before"
    )
    terminal_event = next(
        event for event in audit.events if event.kind == "demo.action" and event.phase == "complete"
    )
    assert terminal_event.correlation.parent_event_id == decision_event.event_id
    assert decision_event.event_id in terminal_event.correlation.causal_event_ids
