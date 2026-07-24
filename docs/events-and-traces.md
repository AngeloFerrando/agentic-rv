# Events and traces

The canonical event model is the stable boundary between agent-system adapters
and monitor-specific views. The JSONL trace records that model before projection,
along with native/normalized monitor contributions and policy decisions.

This document covers event fields, ordering, serialization, audit layout, and
offline replay.

## Public schema versions

Agentic-RV 0.1 uses distinct versions for distinct trust and processing stages:

| Boundary | Version |
| --- | --- |
| Canonical adapter event | `agentic-rv.event/v1` |
| Projected/abstracted monitor request | `agentic-rv.monitor-request/v1` |
| Native result returned by an HTTP monitor | `agentic-rv.monitor-result/v1` |
| Normalized/audited runtime response | `agentic-rv.monitor-response/v1` |
| One JSONL trace record | `agentic-rv.trace/v1` |
| Deployment document | `agentic-rv.deployment/v1` |

Machine-readable Draft 2020-12 JSON Schemas are in [`schemas/`](../schemas/).
The version constants are exported from `agentic_rv`:

```python
from agentic_rv import (
    DEPLOYMENT_SCHEMA,
    EVENT_SCHEMA,
    MONITOR_REQUEST_SCHEMA,
    MONITOR_RESPONSE_SCHEMA,
    MONITOR_RESULT_SCHEMA,
    TRACE_SCHEMA,
)
```

The native HTTP result and normalized monitor response are intentionally
different. The remote monitor returns its own verdict; Agentic-RV adds status,
normalization, registration authority, latency, and lateness afterward.

## Canonical event

Every adapter submits an immutable `CanonicalEvent`.

```json
{
  "schema_version": "agentic-rv.event/v1",
  "event_id": "d8df58ed-3d0f-4498-b1a4-42fdd5e54682",
  "sequence": 17,
  "observed_at": "2026-07-23T10:15:30.123456+00:00",
  "source": {
    "adapter_type": "mcp",
    "adapter_id": "application-mcp"
  },
  "kind": "mcp.tool.call",
  "phase": "before",
  "classification": "decision",
  "scope": {
    "trace_id": "conversation-4",
    "run_id": "agent-run-9",
    "path": ["planner", "tools"],
    "node": "search",
    "branch": "task-2"
  },
  "correlation": {
    "operation_id": "call-31",
    "parent_event_id": null,
    "causal_event_ids": [],
    "protocol_ids": {
      "mcp_method": "call_tool"
    }
  },
  "payload": {
    "method": "call_tool",
    "name": "search",
    "arguments": {"query": "runtime verification"}
  },
  "metadata": {},
  "posthoc_reactions": ["log"],
  "decision": {
    "supported_reactions": ["allow", "block", "log", "replace"],
    "deadline_ms": 500
  }
}
```

### Envelope fields

| Field | Meaning |
| --- | --- |
| `schema_version` | Exactly `agentic-rv.event/v1`. |
| `event_id` | Non-empty identity. `CanonicalEvent.create()` generates a UUID string by default. |
| `sequence` | Positive runtime-assigned total-order position; null before live ingestion. |
| `observed_at` | Timezone-aware construction timestamp, serialized in UTC. |
| `source` | Adapter family and deployment-local instance ID. |
| `kind` | Stable semantic event name used by subscriptions. |
| `phase` | Lifecycle position such as `before`, `update`, `complete`, or `error`. |
| `classification` | `observation` or `decision`. |
| `scope` | Nested execution location. |
| `correlation` | Causal and protocol identifiers. |
| `payload` | Operation/event data. |
| `metadata` | Adapter annotations not treated as the primary domain payload. |
| `posthoc_reactions` | Reactions available after this event; defaults to `log`. |
| `decision` | Live control capabilities and budget; present only for decision events. |

`kind` and `phase` are non-empty strings rather than closed enums. This lets custom
adapters add taxonomies without changing the event schema. The built-in
taxonomies are summarized in [Adapters](adapters.md).

### Classification

An observation has:

```json
{
  "classification": "observation",
  "decision": null
}
```

It never waits for a policy decision.

A decision has:

```json
{
  "classification": "decision",
  "decision": {
    "supported_reactions": ["allow", "block", "log"],
    "deadline_ms": 250
  }
}
```

It is valid only at a still-controllable boundary. The reaction set must be
non-empty and include at least `allow` or `log` as a no-op baseline. An
observation cannot carry decision metadata, and a decision cannot omit it.

### Scope

`Scope` describes where an event belongs:

| Field | Meaning |
| --- | --- |
| `trace_id` | End-to-end execution/conversation identifier. |
| `run_id` | One local run or task identifier. |
| `path` | Hierarchical nesting, represented as a list of strings. |
| `node` | Current logical node. |
| `branch` | Concurrent branch/task identifier. |

All fields except `path` may be null. Scope is descriptive; it does not replace
the canonical sequence.

### Correlation

`Correlation` relates events across adapter boundaries:

| Field | Meaning |
| --- | --- |
| `operation_id` | Identifier for the logical operation. |
| `parent_event_id` | Immediate causal parent, where known. |
| `causal_event_ids` | Additional causal ancestors. |
| `protocol_ids` | JSON mapping for SDK/protocol identifiers. |

Nested built-in wrappers bind a child `RuntimeContext`, preserving scope and
correlation when one instrumented operation calls another.

An intervention outcome refers back to the decision event with
`parent_event_id`/`causal_event_ids` and uses kind `runtime.intervention`.

### Payload versus metadata

There is no semantic enforcement between payload and metadata, but adapters
follow this convention:

- payload contains the monitored operation, input, output, update, or error;
- metadata describes the adapter representation or event interpretation.

Both are excluded from the default monitor projection and both are present in the
raw trace.

## Ordering

One private runtime loop assigns canonical sequence values.

- Sequences are positive and strictly increasing within one `Runtime`.
- Event IDs must be unique within a live runtime.
- A monitor's matching requests are evaluated serially in canonical order.
- Different monitors may evaluate concurrently.
- Concurrent producer threads or event loops are ordered when ingestion acquires
  the runtime's sequencing lock.
- `observed_at` is not a distributed or causal ordering mechanism.

`publish(event)` returns a concurrent future and is designed for callbacks that
must not wait. `observe(event)` waits for sequencing and queueing, but not monitor
evaluation. `decide(event)` waits for synchronous monitor arbitration.

For cross-process analysis, combine explicit trace/correlation identifiers with
application-level clocks or distributed tracing. Agentic-RV does not merge
sequences from separate runtime instances.

## Serialization

Canonical values are recursively copied into immutable JSON-compatible
containers. Supported conversions include:

| Input | JSON representation |
| --- | --- |
| `None`, bool, int, finite float, string | corresponding JSON scalar |
| non-finite float | string form |
| `StrEnum` | string value |
| datetime | UTC ISO 8601 string |
| UUID | string |
| bytes | `{"encoding":"base64","data":"..."}` |
| dataclass | object of fields |
| protobuf message, when protobuf support is available | protobuf JSON mapping |
| Pydantic-like `model_dump()` | dumped mapping/value |
| object with `to_dict()` | returned mapping/value |
| set/frozenset | deterministically `repr`-sorted array |
| exception | type/message object |
| unsupported object | qualified type plus `unserializable: true` marker |

Mappings must have string keys. Cyclic containers fail serialization rather than
silently truncating. Adapters should expose stable domain values when monitors
need more than an opaque marker.

## Projection and the trace boundary

The processing order is:

```text
CanonicalEvent
    -> raw trace event record
    -> per-monitor projection
    -> optional abstraction
    -> MonitorRequest.observation
```

Each monitor may receive a different observation. The trace does not store a
separate projected request record; it stores the canonical source event and the
event IDs needed to associate later monitor responses.

This separation is important:

- projection is a least-privilege boundary for a particular monitor;
- trace storage is a deployment-wide audit boundary;
- a safe projection does not make the trace safe to disclose to that monitor or
  any other party.

## JSONL trace format

Every non-empty line is one JSON object:

```json
{
  "trace_schema": "agentic-rv.trace/v1",
  "record_type": "event",
  "recorded_at": "2026-07-23T10:15:30.124000+00:00",
  "data": {
    "schema_version": "agentic-rv.event/v1",
    "event_id": "d8df58ed-3d0f-4498-b1a4-42fdd5e54682",
    "sequence": 17
  }
}
```

`data` contains the complete serialized object; it is abbreviated above.

Record types:

| `record_type` | `data` |
| --- | --- |
| `event` | Full `CanonicalEvent`. |
| `monitor_response` | Full normalized `MonitorResponse`. |
| `decision` | Full selected `Decision`. |

`recorded_at` is the audit-write timestamp. The event's own `observed_at` is when
the adapter constructed it. Use event `sequence` for canonical order.

Monitor responses and decisions are written when they occur and may be interleaved
with later event records, especially for asynchronous monitors. One event can have
multiple response-related records: for example, an online timeout followed by a
late completion. Post-hoc policy can also create advisory decisions for
observation/asynchronous responses.

### Enable tracing

```yaml
runtime:
  trace:
    enabled: true
    path: traces/run-001.jsonl
    flush_each_record: true
```

A relative path in file-backed configuration is resolved beside the deployment
file. Parent directories are created. Declarative tracing exclusively creates a
new file and fails if the target exists.

`flush_each_record: true` reduces buffered-loss exposure but does not make a write
transactional or durable against every storage failure.

### Sensitive content

The writer has no declarative redaction, encryption, signature, rotation,
retention, or access-control layer. Treat the file as containing:

- raw prompts, messages, tool arguments, resource URIs, and results;
- exception text;
- user and protocol identifiers;
- monitor-native verdicts and diagnostics;
- replacement proposals;
- policy decisions.

Keep traces out of source control and public artifact bundles unless they are
separately sanitized and reviewed.

## Programmatic audit writers

For embedded use, `Runtime` accepts any object implementing:

```python
class AuditWriter:
    def write_event(self, event): ...
    def write_response(self, response): ...
    def write_decision(self, decision): ...
    def flush(self): ...
    def close(self): ...
```

Available implementations:

- `NullAuditWriter`: no output;
- `MemoryAuditWriter`: lists useful for tests/embedding;
- `JSONLTraceWriter`: thread-safe JSONL file output.

An audit sink is operationally independent from monitor delivery. Event, response,
and decision write failures are logged, increment `Runtime.stats()["audit_errors"]`,
and move a running runtime to `degraded`; they do not suppress a decision,
post-hoc advisory handler, or later monitor delivery. Explicit `flush()` and
`close()` calls still surface audit durability errors, but only after queues have
been drained and shutdown cleanup has been attempted.

`JSONLTraceWriter` supports an `event_transform` callable programmatically. It
transforms only event records, not monitor responses or decisions, so it is not a
complete secret scrubber. The writer always uses exclusive creation; appending
across runtimes could restart canonical sequences and make a trace unreplayable.

## Reading traces

```python
from agentic_rv.trace import iter_trace_records, read_events

for record in iter_trace_records("traces/run-001.jsonl"):
    print(record["record_type"])

events = read_events("traces/run-001.jsonl")
```

`iter_trace_records` checks JSON syntax, object shape, and trace schema with
line-numbered errors.

`read_events` selects only `record_type == "event"`, reconstructs
`CanonicalEvent` objects, and additionally requires:

- every event has a sequence;
- sequences are strictly increasing in file event order;
- event IDs are unique.

Monitor-response and decision records are not inputs to replay. Replay recomputes
responses using the monitors configured now.

## CLI replay

```bash
agentic-rv replay deployment.yaml traces/run-001.jsonl
```

The output summarizes event and response counts by status, verdict, and monitor,
then includes individual normalized responses.

```bash
agentic-rv replay \
  deployment.yaml \
  traces/run-001.jsonl \
  --summary-only \
  --compact
```

By default, replay calls optional monitor `reset()` hooks first. Disable only when
the monitor is known to be in the correct initial state:

```bash
agentic-rv replay deployment.yaml traces/run-001.jsonl --no-reset
```

The CLI:

1. loads the deployment;
2. makes a fresh copy with configured trace output disabled;
3. validates trace event order and identity;
4. starts new monitor instances;
5. replays every canonical event in order with `offline=True`;
6. closes the deployment.

It does not invoke built-in/custom adapters or decision policy.

## Programmatic replay

```python
from agentic_rv import Deployment
from agentic_rv.trace import read_events


async def replay() -> None:
    deployment = Deployment.load("deployment.yaml")
    try:
        report = await deployment.runtime.replay(
            read_events("traces/run-001.jsonl"),
            reset=True,
        )
        for response in report.responses:
            print(response.monitor_id, response.status, response.verdict)
    finally:
        await deployment.aclose()
```

Replay has strict lifecycle semantics:

- it requires a fresh runtime with no live event history;
- each runtime may replay only once;
- events retain their recorded sequence;
- requests have `offline=True`;
- decision events retain `decision=True` but no policy is invoked;
- after replay, the runtime is offline-only and rejects live observations or
  decisions.

Use the CLI unless programmatic access to `ReplayReport` is required; it
automatically avoids writing orphan replay responses into a configured live trace.

## What replay can and cannot establish

Replay can:

- deliver the same recorded canonical event prefix to new monitor versions;
- compare formalism or normalizer behavior on a shared trace;
- test projection and abstraction changes;
- obtain fresh normalized response summaries;
- evaluate monitor reset and deterministic-prefix behavior.

Replay cannot:

- recover events that were never instrumented or recorded;
- reproduce external state that an abstraction/monitor reads nondeterministically;
- guarantee the monitor receives the same input after its projection or
  abstraction configuration changes;
- invoke or validate historical adapter interventions;
- change a historical operation;
- prove equivalence between a recorded system and a current SDK/runtime version.

For reproducible research, retain the deployment, package versions, monitor
artifact/version, relevant external-state snapshot, and trace together—subject to
the trace's security requirements.
