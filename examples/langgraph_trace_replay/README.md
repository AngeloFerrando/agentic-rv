# LangGraph — JSONL trace and offline replay

This example runs a **real compiled LangGraph `StateGraph`**, records the live
Agentic-RV audit stream as versioned JSONL, and delivers the recorded canonical
events to a fresh monitor in offline replay mode.

Replay is analysis, not simulation: it does not invoke LangGraph, the adapter,
the policy, the guarded function, or any application side effect.

## Run it

From the repository root:

```bash
python -m pip install -e ".[langgraph]"
python -m agentic_rv.cli validate examples/langgraph_trace_replay/deployment.yaml
python -m examples.langgraph_trace_replay.app
```

The app creates a unique trace file in a fresh temporary directory and prints
its absolute path. A typical result contains:

```json
{
  "events_recorded": 12,
  "events_replayed": 12,
  "graph_result": {
    "action": "read_records",
    "result": "executed:read_records"
  },
  "replay_all_offline": true,
  "replay_reset_counts": [
    1
  ],
  "side_effects": [
    "read_records"
  ],
  "trace_path": "/tmp/agentic-rv-trace-.../trace-....jsonl"
}
```

Event counts can vary with SDK instrumentation. The invariants are that every
recorded event is replayed in order, replay requests are marked `offline`, the
fresh monitor is reset once, and the application side effect happens only
during the live run.

To choose where the unique trace is retained:

```bash
python -m examples.langgraph_trace_replay.app --output-dir /tmp/agentic-rv-demo
```

The filename contains a random identifier. `JSONLTraceWriter` refuses to open
an existing path, so traces are never silently overwritten.

## Inspect and replay with the CLI

Substitute the printed path for `TRACE.jsonl`:

```bash
head -n 3 TRACE.jsonl
python -m agentic_rv.cli replay \
  examples/langgraph_trace_replay/deployment.yaml \
  TRACE.jsonl \
  --summary-only
```

The replay command constructs a fresh runtime, disables configured trace output
for that runtime, calls the monitor's optional `reset()` hook, and emits a JSON
summary. It never appends response-only rows to the input trace.

## What the trace contains

The append-only stream has three record types:

- `event`: the raw canonical event, including its delivery sequence;
- `monitor_response`: the native and normalized monitor result; and
- `decision`: the live policy reaction selected at an interposing boundary.

`read_events(...)` selects and validates canonical event records for replay. It
rejects missing or non-increasing sequences and duplicate event identifiers.
During replay, decision-classified events are monitor inputs only: recorded
decisions are not re-applied and new policy decisions are not produced.

Audit traces contain canonical events **before per-monitor projection** and may
therefore contain sensitive application data. Protect trace files as production
telemetry, set a deliberate retention policy, and avoid recording secrets that
are not required for later analysis.

## Why the monitor has `reset`

[`monitor.py`](monitor.py) models a stateful verification engine with a request
counter. Agentic-RV serializes calls to one monitor instance. Before a fresh
offline replay, its optional `reset()` hook restores the initial verification
state. Replay responses include `offline: true` and `reset_count: 1`, making
both guarantees visible in this demonstration.

Use `--no-reset` only when the monitor instance is already in the exact state
required by the experiment. The default reset is safer for reproducibility.

## Re-evaluate a specification

The canonical trace is independent of the monitor formalism. You can change the
monitor implementation, projection, abstraction, normalizer, or subscriptions
in `deployment.yaml`, then replay the same trace to compare results. The new
monitor receives the recorded events under the new specification.

This is not a substitute for replaying the underlying agent system when a
property depends on unrecorded environmental state or nondeterministic effects.
It answers: “How does this monitor evaluate these recorded canonical events?”

Run the focused tests with:

```bash
pytest -q tests/examples/test_langgraph_trace_replay.py
```
