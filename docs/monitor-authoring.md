# Monitor authoring

Monitors are deliberately user-supplied. Agentic-RV does not prescribe how a
verdict is computed; it prescribes only the integration protocol needed to route,
order, normalize, audit, and act on that verdict.

A monitor can be:

- a Python object with `evaluate(request)`;
- a plain Python callable;
- a service implementing the versioned JSON-over-HTTP protocol.

It may be stateless or stateful, synchronous or asynchronous, and may return any
JSON-compatible native verdict for which a normalizer is configured.

## Contract at a glance

For every matching canonical event, the runtime:

1. applies the monitor's projection;
2. applies its optional abstraction;
3. constructs a `MonitorRequest`;
4. delivers requests to that monitor instance serially;
5. converts its output to `MonitorResult`;
6. normalizes the native verdict into the common verdict domain;
7. emits an auditable `MonitorResponse`.

Your monitor should:

- accept exactly one `MonitorRequest`;
- treat requests as an ordered prefix using `request.sequence`;
- return promptly and honor `request.deadline_at` when present;
- return `None` only when it intentionally has no verdict;
- keep diagnostics and replacement proposals JSON-compatible;
- implement `reset()` if state must be restored before replay;
- avoid hidden side effects in its factory and lifecycle hooks;
- never assume it sees fields outside its configured projection.

## Python monitor protocol

### Minimal monitor

```python
from collections.abc import Mapping

from agentic_rv import MonitorRequest, MonitorResult


class BalanceMonitor:
    def evaluate(self, request: MonitorRequest) -> MonitorResult:
        observation = request.observation
        payload = (
            observation.get("payload", {})
            if isinstance(observation, Mapping)
            else {}
        )
        amount = payload.get("amount") if isinstance(payload, Mapping) else None
        unsafe = request.decision and isinstance(amount, (int, float)) and amount > 1000
        return MonitorResult(
            verdict="violation" if unsafe else "satisfied",
            diagnostics={"amount": amount, "offline": request.offline},
            final=unsafe,
        )


def create_balance_monitor() -> BalanceMonitor:
    # The factory must be synchronous.
    return BalanceMonitor()
```

Configure the import target and native mapping:

```yaml
monitors:
  - id: balance
    implementation:
      type: python
      factory: my_project.monitors:create_balance_monitor
    subscriptions:
      - my_agent.payment
    projection:
      include:
        - event_id
        - sequence
        - kind
        - phase
        - classification
        - scope.trace_id
        - scope.run_id
        - payload.amount
    normalizer:
      type: mapping
      mapping:
        satisfied: permit
        violation: reject
```

`factory` uses strict `package.module:attribute` syntax. The package must be
installed or otherwise importable in the process running Agentic-RV. The
configuration file's directory is not automatically added to `sys.path`.

The factory receives configured keyword arguments after explicit environment
references are resolved. It must return either a callable or an object with a
callable `evaluate` attribute. It must not return an awaitable. Evaluation itself
may be sync or async.

### Callable and asynchronous forms

A plain callable is valid:

```python
from agentic_rv import MonitorRequest


def evaluate(request: MonitorRequest) -> str:
    return "permit"


def create_monitor():
    return evaluate
```

An asynchronous monitor is also valid:

```python
from agentic_rv import MonitorRequest, MonitorResult


class RemoteAutomatonFacade:
    async def evaluate(self, request: MonitorRequest) -> MonitorResult:
        verdict = await evaluate_prefix(request.observation)
        return MonitorResult(verdict=verdict)
```

Synchronous functions run in daemon plugin threads. Async functions execute on the
runtime's private event loop. Do not call Agentic-RV's blocking `*_sync` APIs from
code already executing on that loop.

## `MonitorRequest`

The Python object and HTTP request share the
`agentic-rv.monitor-request/v1` schema.

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | string | Exactly `agentic-rv.monitor-request/v1`. |
| `monitor_id` | string | Deployment-local registration ID. |
| `event_id` | string | ID of the canonical event being evaluated. |
| `sequence` | positive integer | Authoritative total order assigned by this runtime. |
| `trace_id` | string or null | Convenience copy of the **authorized projected** `scope.trace_id`; null if omitted/dropped or non-string after redaction. |
| `decision` | boolean | Whether the original operation was a held decision point. |
| `offline` | boolean | Whether this delivery is from replay. |
| `deadline_at` | ISO 8601 string/datetime or null | Absolute overall decision deadline, when applicable. |
| `observation` | JSON value | Result of projection followed by abstraction. |

Do not use `observed_at` or local arrival time to order state. Use `sequence`.
`decision=True` during offline replay describes the historical event; it does not
mean a live operation is waiting.

The request's `trace_id` does not bypass projection. If `scope.trace_id` is masked
or hashed in the projected view, the same redacted string appears in the envelope;
if it is excluded or dropped, the envelope value is null.

### JSON compatibility

Adapters convert common Python and SDK values to deterministic JSON-compatible
data before events become monitor input:

- mappings, sequences, sets, and dataclasses;
- timezone-aware or naive datetimes, normalized to UTC;
- UUIDs;
- bytes as a base64 envelope;
- supported protobuf messages;
- objects with `model_dump()` or `to_dict()`;
- exceptions as type/message objects.

An unsupported object becomes a marker containing its qualified type and
`unserializable: true`. Cycles and mappings with non-string keys fail
serialization. Design adapters and abstractions around stable data, not opaque SDK
object identity.

## Return values and their meaning

### `None`

Returning `None` produces:

```text
status = no_verdict
normalized verdict = inconclusive
```

For a mandatory synchronous monitor, this is a policy failure. `None` never means
permit.

### Raw native verdict

Returning any JSON-compatible value is shorthand for:

```python
MonitorResult(verdict=value)
```

The configured normalizer must accept it.

### `MonitorResult`

```python
MonitorResult(
    verdict="violation",
    diagnostics={"state": "q_reject", "rule": "P1"},
    replacement={"amount": 1000},
    final=True,
)
```

| Field | Meaning |
| --- | --- |
| `verdict` | Native, formalism-specific JSON value sent to the normalizer. |
| `diagnostics` | JSON object recorded in the audit response. It does not influence built-in policy. |
| `replacement` | Optional proposal considered only under the explicit replacement policy. |
| `final` | Optional monitor metadata recorded in the response. It does not stop future delivery or bypass policy. |

Monitor exceptions, invalid result shapes, abstraction errors, and normalization
errors become `status=error`, `verdict=error` contributions. Do not rely on an
exception being invisible.

### Internal normalized response

Agentic-RV creates `MonitorResponse` after evaluation. Its wire schema is
`agentic-rv.monitor-response/v1` and includes status, normalized and native
verdicts, diagnostics, replacement, monitor policy metadata, latency, and whether
the result was late. This is an internal/audit contribution; an HTTP monitor
service does **not** construct it.

## Native verdict normalization

Normalizers are explicit so the framework never guesses the semantics of a native
value.

### Common

```yaml
normalizer:
  type: common
```

The monitor must return exactly one of:

```text
permit
reject
inconclusive
error
```

The corresponding `CommonVerdict` enum values are also accepted by Python
monitors.

### Mapping

The compact object syntax supports string native keys:

```yaml
normalizer:
  type: mapping
  mapping:
    green: permit
    red: reject
    unknown: inconclusive
```

Use entries for any JSON-native value, including booleans, numbers, lists, objects,
or null:

```yaml
normalizer:
  type: mapping
  entries:
    - native: true
      verdict: permit
    - native:
        state: accepting
        code: 7
      verdict: reject
```

Comparison is structural after JSON conversion. Every native value your monitor
can emit should have a mapping.

### Threshold

```yaml
normalizer:
  type: threshold
  inconclusive_at: 0.50
  reject_at: 0.80
```

For numeric risk `x`:

| Range | Verdict |
| --- | --- |
| `x < inconclusive_at` | `permit` |
| `inconclusive_at <= x < reject_at` | `inconclusive` |
| `x >= reject_at` | `reject` |

Booleans are not treated as numbers. Thresholds must be finite and
`inconclusive_at <= reject_at`.

## Stateful monitors and lifecycle

The runtime calls these optional zero-argument methods when present:

```python
class StatefulMonitor:
    def start(self) -> None:
        """Allocate or verify resources before the first request."""

    def reset(self) -> None:
        """Restore the initial prefix state before explicit reset or replay."""

    def close(self) -> None:
        """Release resources during bounded shutdown."""
```

Each hook may instead be async. Requests to one monitor instance are serial, so
ordinary mutable state does not need reentrancy protection against another
`evaluate` call from the same runtime. Different monitor instances can run
concurrently.

`start()` is invoked in registration order. `close()` is invoked in reverse order.
If startup fails, already attempted monitors are closed. The runtime cannot restart
after close.

For replay, implement `reset()` whenever a monitor has prefix-dependent state. If
the method is absent, reset is a no-op. A stronger isolation strategy is to replay
in a new process with fresh monitor instances.

Never register the same stateful object under two monitor IDs programmatically;
the runtime rejects that aliasing.

## Subscriptions, projection, and abstraction

### Subscriptions

Subscriptions are one or more case-sensitive shell-style patterns matched against
canonical event `kind`:

```yaml
subscriptions:
  - langgraph.tool
  - mcp.*
  - my_agent.payment.*
```

Be intentional about broad patterns. They affect monitor load, state prefix, and
data exposure.

### Projection

Projection paths are dot-separated mapping keys. `*` selects every mapping key or
list item at one level; numeric components address list indices.

```yaml
projection:
  include:
    - event_id
    - sequence
    - kind
    - phase
    - payload.messages.*.role
    - payload.messages.*.content
  exclude:
    - payload.messages.*.internal_metadata
  redact:
    payload.messages.*.content: hash
  allow_all: false
  mask: "[REDACTED]"
```

Redaction strategies are:

- `drop`: remove a mapping field; a selected list item becomes `null`;
- `mask`: replace the value with the configured mask string;
- `hash`: replace it with `sha256:<hex digest>`.

The hash is deterministic and unsalted. It is useful for equality/pseudonymization
but is not anonymization and is vulnerable to guessing low-entropy inputs.

`allow_all: true` requires an empty `include` list and exposes the full canonical
event before exclusions/redactions. Prefer explicit inclusion.

### Abstraction

Configure a one-argument callable:

```yaml
abstraction: my_project.abstractions:to_atomic_propositions
input_domain: atomic-propositions/v2
```

```python
from collections.abc import Mapping


def to_atomic_propositions(view: Mapping[str, object]) -> list[str]:
    propositions = []
    # Derive only from fields authorized by projection.
    return propositions
```

`input_domain` is descriptive metadata in this release; the runtime does not
validate the abstraction output against it. The abstraction is trusted Python
code and can fail or perform side effects. Keep it deterministic, fast, and free
of external I/O for online decision paths.

### Epsilon/no-symbol semantics

A programmatic projection or configured abstraction may return `None` to mean
that this canonical event produces no symbol for this monitor. The runtime skips
delivery completely: there is no `MonitorRequest`, response, timeout, or policy
contribution.

This differs from `evaluate(request) -> None`, which means the monitor was
invoked but returned no verdict and therefore produces an inconclusive/failure
contribution.

Subscription matching and the observation function jointly define monitor
applicability. `mandatory: true` means mandatory **when an applicable synchronous
contribution is produced**; it does not turn an epsilon event into a failure. If
every synchronous registration yields epsilon for a decision, policy uses the
“no synchronous monitor applies” path and selects `permit_reaction`. Test this
case explicitly when abstraction is used as an event filter.

## Monitor participation and authority

These fields are independent:

```yaml
mode: synchronous
mandatory: true
priority: 100
deadline_ms: 200
allowed_reactions: [block, log]
queue_size: 0
```

- `mode: synchronous` waits for the monitor on decision events, subject to the
  overall decision deadline.
- `mode: asynchronous` never participates in the held decision; its result is
  post-hoc.
- `mandatory: true` makes reject/failure decisive according to policy.
- `mandatory` applies only after subscription/projection/abstraction make the
  monitor applicable; an epsilon (`None`) observation emits no contribution.
- `mandatory: false` uses optional-monitor policy.
- `priority` ranks monitors for deterministic ordering and the priority strategy.
- `deadline_ms` is a per-invocation budget beginning when delivery is dispatched;
  queue waiting consumes it.
- `allowed_reactions` limits the authority policy may derive from this monitor.
- `queue_size: 0` is unbounded; a positive size can overflow and desynchronize the
  monitor.

Do not grant a monitor reactions it should not be able to trigger. `allow` and
`log` are baseline policy outcomes; stronger reactions require authorization by
every decisive response and support at the active adapter boundary.

## Deadlines and cancellation

For decision events, `request.deadline_at` is the wall-clock representation of the
overall adapter deadline captured at runtime decision entry, before lazy startup.
Runtime startup, sequencing/audit, projection, abstraction, evaluation,
normalization, policy, and replacement validation consume it. Final decision
recording and adapter-side reaction application may add latency afterward.

A monitor should:

- check the deadline before expensive work;
- use remaining time as the timeout for external calls;
- propagate cancellation in async code;
- avoid long, non-cooperative synchronous calls;
- make retries fit within the remaining budget.

The runtime can report a timeout without terminating arbitrary synchronous Python
code. To preserve state order, the per-monitor worker waits for late work before
processing the next request. Late output is audited and routed as post-hoc advice.

An asynchronous monitor on an ordinary observation has no overall decision
deadline. Resource limits remain the monitor author's responsibility.

## HTTP monitor protocol

The built-in HTTP client sends one JSON `POST` per request.

### Request

```http
POST /evaluate HTTP/1.1
content-type: application/json
accept: application/json
```

```json
{
  "schema_version": "agentic-rv.monitor-request/v1",
  "monitor_id": "balance",
  "event_id": "7e286109-b669-43b5-ad89-b4064924f42d",
  "sequence": 42,
  "trace_id": "conversation-17",
  "decision": true,
  "offline": false,
  "deadline_at": "2026-07-23T12:30:00.250000+00:00",
  "observation": {
    "kind": "my_agent.payment",
    "payload": {"amount": 1200}
  }
}
```

### Native result

The service returns the distinct native-result envelope
`agentic-rv.monitor-result/v1`:

```json
{
  "schema_version": "agentic-rv.monitor-result/v1",
  "event_id": "7e286109-b669-43b5-ad89-b4064924f42d",
  "monitor_id": "balance",
  "verdict": "violation",
  "diagnostics": {
    "state": "q_reject"
  },
  "replacement": null,
  "final": true
}
```

Required envelope behavior:

- `schema_version` must be exactly `agentic-rv.monitor-result/v1`;
- `event_id` and `monitor_id` must exactly echo the request;
- a normal result must include `verdict`; its value may be any JSON value and is
  passed to the configured normalizer;
- a no-verdict result contains only `schema_version`, `event_id`, and
  `monitor_id`—in particular, it omits `verdict`, `diagnostics`, `replacement`,
  and `final`;
- `diagnostics`, when present, must be an object;
- `final`, when present, must be boolean or null;
- `replacement` may be any JSON value;
- unknown fields, including fields from the normalized
  `agentic-rv.monitor-response/v1` schema, are rejected;
- the response media type must be `application/json`;
- the response body must not exceed configured `max_response_bytes`.

For example, the complete no-verdict response is:

```json
{
  "schema_version": "agentic-rv.monitor-result/v1",
  "event_id": "7e286109-b669-43b5-ad89-b4064924f42d",
  "monitor_id": "balance"
}
```

An explicit `"verdict": null` is a native JSON `null` verdict and is therefore
sent to the configured normalizer. It is not the no-verdict shape.

Do not return `agentic-rv.monitor-response/v1`; that is the normalized audit
record generated inside Agentic-RV after your native result is received.

The exported constants avoid string duplication:

```python
from agentic_rv import MONITOR_REQUEST_SCHEMA, MONITOR_RESULT_SCHEMA
```

See
[`examples/langgraph_http_monitor/`](../examples/langgraph_http_monitor/)
for a complete local HTTP service, real client, and LangGraph control boundary.

### HTTP configuration

```yaml
implementation:
  type: http
  url: https://monitor.example.org/v1/evaluate
  headers:
    authorization:
      $env: MONITOR_TOKEN
      prefix: "Bearer "
  timeout_seconds: 2.0
  retries: 1
  retry_backoff_seconds: 0.1
  verify_tls: true
  allow_insecure_http: false
  max_response_bytes: 1048576
```

Redirects are disabled. The overall request budget caps transport timeout,
backoff, and retries. HTTPS verification is enabled by default. Clear HTTP
requires both an `http://` URL and `allow_insecure_http: true`; use that only for
local development. Authentication, authorization, certificate deployment, server
resource bounds, and replay protection are deployment responsibilities.

## Replacement proposals

A monitor proposal is data, not executable authority. It can be applied only when:

1. policy enables replacement proposals;
2. the rejecting/decisive monitor authorizes `replace`;
3. the active adapter supports replacement at that operation;
4. a user-supplied validator accepts and returns a safe value;
5. the returned value has a shape understood by that adapter boundary.

Different adapters accept different replacement shapes. Keep monitor proposals
specific to the subscribed event taxonomy and document the contract between your
monitor and validator.

Never treat a monitor-supplied path, command, URL, code string, or serialized
object as trusted merely because it passed through Agentic-RV.

## Conformance checklist

Before deploying a monitor, test:

- permit, reject, inconclusive, and error normalization;
- intentional no-verdict behavior;
- projection with absent, nested, wildcard, and redacted fields;
- state order across mixed observation and decision events;
- startup, reset, replay, and shutdown from clean and failed states;
- per-monitor and overall deadline expiry;
- cancellation and a result that completes late;
- queue overflow if using a bounded queue;
- JSON serialization of every diagnostic and replacement shape;
- malformed HTTP schema, mismatched IDs, wrong content type, oversized body, and
  transport failure for remote monitors;
- each failure mode and adapter capability fallback;
- the exact pre-effect boundary on which a strong reaction is expected.

The packaged
[`ActionDenylistMonitor`](../src/agentic_rv/examples/monitor_stub.py) is a small
protocol example, not a verification formalism or production policy.
