"""Fresh-process benchmark case implementations."""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TypedDict

from agentic_rv.adapters.base import BaseAdapter
from agentic_rv.adapters.langgraph import LangGraphAdapter
from agentic_rv.errors import OperationBlocked
from agentic_rv.models import (
    CommonVerdict,
    MonitorMode,
    Reaction,
)
from agentic_rv.monitors import MappingNormalizer, MonitorRegistration
from agentic_rv.projection import FieldProjection
from agentic_rv.runtime import Runtime
from agentic_rv.trace import JSONLTraceWriter, NullAuditWriter
from evaluation.benchmarks.specs import Condition

_SUPPORTED = frozenset({Reaction.ALLOW, Reaction.LOG, Reaction.BLOCK})
_AUTHORITY = frozenset({Reaction.ALLOW, Reaction.LOG, Reaction.BLOCK})
_HEADER_FIELDS = (
    "event_id",
    "sequence",
    "kind",
    "phase",
    "classification",
)


class BenchmarkCase(ABC):
    """One initialized condition whose startup is outside measured batches."""

    @abstractmethod
    def run_once(self) -> None:
        """Execute one logical operation."""

    def settle(self) -> None:
        """Drain work that belongs to the preceding measured batch."""

        return None

    def snapshot(self) -> dict[str, int | float | str | bool]:
        """Return monotonic validation and accounting counters."""

        return {}

    def close(self) -> None:
        """Release runtime threads and files."""

        return None


class DirectCallableCase(BenchmarkCase):
    def __init__(self) -> None:
        self.side_effects = 0

    def run_once(self) -> None:
        self.side_effects += 1

    def snapshot(self) -> dict[str, int]:
        return {"side_effects": self.side_effects, "blocked_operations": 0}


class _ImmediateMonitor:
    """A minimal native-async oracle, intentionally doing no artificial work."""

    def __init__(self, verdict: CommonVerdict) -> None:
        self.verdict = verdict
        self.calls = 0

    async def evaluate(self, _request: Any) -> CommonVerdict:
        self.calls += 1
        return self.verdict


def _registration(
    monitor_id: str,
    monitor: _ImmediateMonitor,
    *,
    subscriptions: tuple[str, ...],
    projection: FieldProjection | None = None,
) -> MonitorRegistration:
    return MonitorRegistration(
        monitor_id=monitor_id,
        monitor=monitor,
        subscriptions=subscriptions,
        projection=projection or FieldProjection(include=_HEADER_FIELDS),
        mode=MonitorMode.SYNCHRONOUS,
        mandatory=True,
        allowed_reactions=_AUTHORITY,
    )


class GuardedToolCase(BenchmarkCase):
    """LangGraph native-tool interposition with a known allow/block outcome."""

    def __init__(self, monitor_count: int, verdict: CommonVerdict) -> None:
        self.side_effects = 0
        self.blocked_operations = 0
        self.monitors = tuple(_ImmediateMonitor(verdict) for _ in range(monitor_count))
        registrations = tuple(
            _registration(
                f"immediate-{index}",
                monitor,
                subscriptions=("langgraph.tool",),
            )
            for index, monitor in enumerate(self.monitors)
        )
        self.runtime = Runtime(registrations)
        self.runtime.start_sync()
        self.adapter = LangGraphAdapter(self.runtime, decision_timeout_ms=5_000)

        def effect() -> None:
            self.side_effects += 1

        self.guarded = self.adapter.guard_tool(effect, name="benchmark_effect")

    def run_once(self) -> None:
        try:
            self.guarded()
        except OperationBlocked:
            self.blocked_operations += 1

    def settle(self) -> None:
        # Synchronous LangGraph wrappers publish terminal observations without
        # waiting for ingestion.  Including flush here measures settled batch
        # cost rather than hiding that background work.
        self.runtime.flush_sync()

    def snapshot(self) -> dict[str, int]:
        stats = self.runtime.stats_sync()
        return {
            **{str(key): int(value) for key, value in stats.items()},
            "side_effects": self.side_effects,
            "blocked_operations": self.blocked_operations,
            "monitor_calls": sum(monitor.calls for monitor in self.monitors),
        }

    def close(self) -> None:
        self.runtime.close_sync()


class PayloadProjectionCase(BenchmarkCase):
    """Decision ingestion with controlled JSON size and projection policy."""

    def __init__(self, payload_bytes: int, projection_name: str) -> None:
        self.payload = {"action": "inspect", "blob": "x" * payload_bytes}
        monitor = _ImmediateMonitor(CommonVerdict.PERMIT)
        if projection_name == "miss":
            subscriptions = ("benchmark.unmatched",)
            projection = FieldProjection(include=_HEADER_FIELDS)
        elif projection_name == "header":
            subscriptions = ("benchmark.payload",)
            projection = FieldProjection(include=_HEADER_FIELDS)
        elif projection_name == "full":
            subscriptions = ("benchmark.payload",)
            projection = FieldProjection(allow_all=True)
        elif projection_name == "hash":
            subscriptions = ("benchmark.payload",)
            projection = FieldProjection(
                include=(*_HEADER_FIELDS, "payload.action", "payload.blob"),
                redact={"payload.blob": "hash"},
            )
        else:
            raise ValueError(f"unknown projection profile {projection_name!r}")

        self.monitor = monitor
        registration = _registration(
            "payload-monitor",
            monitor,
            subscriptions=subscriptions,
            projection=projection,
        )
        self.runtime = Runtime((registration,))
        self.runtime.start_sync()
        self.adapter = BaseAdapter(
            self.runtime,
            adapter_id="payload-benchmark",
            decision_timeout_ms=5_000,
        )

    def run_once(self) -> None:
        self.adapter.request_decision_sync(
            kind="benchmark.payload",
            payload=self.payload,
            supported_reactions=_SUPPORTED,
        )

    def settle(self) -> None:
        self.runtime.flush_sync()

    def snapshot(self) -> dict[str, int]:
        stats = self.runtime.stats_sync()
        return {
            **{str(key): int(value) for key, value in stats.items()},
            "monitor_calls": self.monitor.calls,
            "payload_bytes": len(str(self.payload["blob"])),
        }

    def close(self) -> None:
        self.runtime.close_sync()


class TraceCase(BenchmarkCase):
    """One held decision per operation under a selectable audit sink."""

    def __init__(self, mode: str, work_directory: Path) -> None:
        self.trace_path: Path | None = None
        if mode == "off":
            writer = NullAuditWriter()
        elif mode in {"buffered", "flush"}:
            self.trace_path = work_directory / f"trace-{uuid.uuid4()}.jsonl"
            writer = JSONLTraceWriter(
                self.trace_path,
                flush_each_record=mode == "flush",
            )
        else:
            raise ValueError(f"unknown trace mode {mode!r}")

        self.monitor = _ImmediateMonitor(CommonVerdict.PERMIT)
        registration = _registration(
            "trace-monitor",
            self.monitor,
            subscriptions=("benchmark.trace",),
        )
        self.runtime = Runtime((registration,), audit_writer=writer)
        self.runtime.start_sync()
        self.adapter = BaseAdapter(
            self.runtime,
            adapter_id="trace-benchmark",
            decision_timeout_ms=5_000,
        )

    def run_once(self) -> None:
        self.adapter.request_decision_sync(
            kind="benchmark.trace",
            payload={"action": "read", "value": 1},
            supported_reactions=_SUPPORTED,
        )

    def settle(self) -> None:
        # Runtime flush invokes the audit writer's flush.  Buffered mode is
        # therefore buffered within one calibrated batch, not across batches.
        self.runtime.flush_sync()

    def snapshot(self) -> dict[str, int]:
        stats = self.runtime.stats_sync()
        trace_bytes = (
            self.trace_path.stat().st_size if self.trace_path is not None and self.trace_path.exists() else 0
        )
        return {
            **{str(key): int(value) for key, value in stats.items()},
            "monitor_calls": self.monitor.calls,
            "trace_bytes": trace_bytes,
        }

    def close(self) -> None:
        self.runtime.close_sync()


class _GraphState(TypedDict):
    value: int


class LangGraphCase(BenchmarkCase):
    """Real one-node LangGraph invocation, optionally through the proxy."""

    def __init__(self, *, proxy: bool, monitor_count: int) -> None:
        from langgraph.graph import END, START, StateGraph

        builder = StateGraph(_GraphState)

        def increment(state: _GraphState) -> dict[str, int]:
            return {"value": state["value"] + 1}

        builder.add_node("increment", increment)
        builder.add_edge(START, "increment")
        builder.add_edge("increment", END)
        native_graph = builder.compile()

        self.runtime: Runtime | None = None
        self.monitors: tuple[_ImmediateMonitor, ...] = ()
        if proxy:
            self.monitors = tuple(_ImmediateMonitor(CommonVerdict.PERMIT) for _ in range(monitor_count))
            registrations = tuple(
                _registration(
                    f"graph-monitor-{index}",
                    monitor,
                    subscriptions=("langgraph.run",),
                )
                for index, monitor in enumerate(self.monitors)
            )
            self.runtime = Runtime(registrations)
            self.runtime.start_sync()
            adapter = LangGraphAdapter(self.runtime, decision_timeout_ms=5_000)
            self.graph = adapter.wrap_graph(native_graph)
        else:
            self.graph = native_graph
        self.invocations = 0

    def run_once(self) -> None:
        result = self.graph.invoke({"value": 1})
        if int(result["value"]) != 2:
            raise AssertionError(f"unexpected graph result: {result!r}")
        self.invocations += 1

    def settle(self) -> None:
        if self.runtime is not None:
            self.runtime.flush_sync()

    def snapshot(self) -> dict[str, int]:
        metrics: dict[str, int] = {
            "graph_invocations": self.invocations,
            "monitor_calls": sum(monitor.calls for monitor in self.monitors),
        }
        if self.runtime is not None:
            metrics.update({str(key): int(value) for key, value in self.runtime.stats_sync().items()})
        return metrics

    def close(self) -> None:
        if self.runtime is not None:
            self.runtime.close_sync()


class ReelayDirectCase(BenchmarkCase):
    """Direct native update through the reviewed case-study benchmark hook."""

    def __init__(self) -> None:
        from examples.langgraph_incident_response_reelay.benchmark import (
            direct_monitor_factory,
            direct_update,
            valuation,
        )

        self.monitor = direct_monitor_factory()
        self.update = direct_update
        self.valuation = valuation("triage_incident")
        self.updates = 0
        self.satisfied = 0

    def run_once(self) -> None:
        result = self.update(self.monitor, self.valuation)
        self.updates += 1
        if not result:
            raise AssertionError("fixed neutral Reelay valuation was rejected")
        self.satisfied += 1

    def snapshot(self) -> dict[str, int]:
        return {
            "reelay_updates": self.updates,
            "reelay_satisfied": self.satisfied,
        }


def _reelay_abstraction(view: Mapping[str, Any]) -> Any:
    payload = view.get("payload")
    if not isinstance(payload, Mapping):
        raise TypeError("Reelay benchmark projection is missing payload")
    valuation = payload.get("valuation")
    if valuation is None:
        raise ValueError("Reelay benchmark projection is missing its valuation")
    return valuation


class ReelayAgenticRVCase(BenchmarkCase):
    """Identical fixed Reelay valuation evaluated through the held pipeline."""

    def __init__(self) -> None:
        from examples.langgraph_incident_response_reelay.benchmark import (
            framework_monitor_factory,
            valuation,
        )

        self.monitor = framework_monitor_factory()
        self.valuation = valuation("triage_incident")
        registration = MonitorRegistration(
            monitor_id="reelay-incident-response",
            monitor=self.monitor,
            subscriptions=("benchmark.reelay",),
            projection=FieldProjection(include=(*_HEADER_FIELDS, "payload.valuation")),
            abstraction=_reelay_abstraction,
            normalizer=MappingNormalizer.from_mapping(
                {
                    "satisfied": CommonVerdict.PERMIT,
                    "violation": CommonVerdict.REJECT,
                }
            ),
            mode=MonitorMode.SYNCHRONOUS,
            mandatory=True,
            allowed_reactions=_AUTHORITY,
        )
        self.runtime = Runtime((registration,))
        self.runtime.start_sync()
        self.adapter = BaseAdapter(
            self.runtime,
            adapter_id="reelay-benchmark",
            decision_timeout_ms=5_000,
        )
        self.updates = 0

    def run_once(self) -> None:
        _event, decision = self.adapter.request_decision_sync(
            kind="benchmark.reelay",
            payload={"valuation": self.valuation},
            supported_reactions=_SUPPORTED,
        )
        if decision.reaction is not Reaction.ALLOW:
            raise AssertionError(f"fixed neutral Reelay valuation selected {decision.reaction.value}")
        self.updates += 1

    def settle(self) -> None:
        self.runtime.flush_sync()

    def snapshot(self) -> dict[str, int]:
        stats = self.runtime.stats_sync()
        return {
            **{str(key): int(value) for key, value in stats.items()},
            "reelay_updates": self.updates,
            "reelay_history_steps": int(self.monitor.snapshot()["steps"]),
        }

    def close(self) -> None:
        self.runtime.close_sync()


def create_case(condition: Condition, work_directory: Path) -> BenchmarkCase:
    """Construct a pre-started case from its declarative condition."""

    parameters = condition.parameters
    kind = str(parameters["kind"])
    if kind == "direct":
        return DirectCallableCase()
    if kind == "guarded_tool":
        verdict = CommonVerdict.PERMIT if parameters["verdict"] == "permit" else CommonVerdict.REJECT
        return GuardedToolCase(int(parameters["monitor_count"]), verdict)
    if kind == "payload":
        return PayloadProjectionCase(
            int(parameters["payload_bytes"]),
            str(parameters["projection"]),
        )
    if kind == "trace":
        return TraceCase(str(parameters["trace_mode"]), work_directory)
    if kind == "langgraph_graph":
        return LangGraphCase(
            proxy=bool(parameters["proxy"]),
            monitor_count=int(parameters["monitor_count"]),
        )
    if kind == "reelay_direct":
        return ReelayDirectCase()
    if kind == "reelay_agentic_rv":
        return ReelayAgenticRVCase()
    raise ValueError(f"condition {condition.name!r} has unknown kind {kind!r}")
