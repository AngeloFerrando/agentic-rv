# Configuration reference

Agentic-RV deployments are strict, versioned documents in YAML, JSON, or TOML.
The same typed model drives validation, runtime construction, monitor
registration, and built-in or custom adapter configuration.

The current and only supported document version is:

```yaml
schema_version: agentic-rv.deployment/v1
```

Unknown keys, duplicate keys, invalid enum values, duplicate monitor IDs,
duplicate subscription or projection entries, non-finite numbers, and incorrect
types are errors. Values are not silently coerced: `"false"` is a string, not a
boolean, and `"200"` is not an integer.

## Commands

Validate a deployment and all import targets:

```bash
agentic-rv validate deployment.yaml
```

This also requires the optional SDK modules for every enabled built-in adapter.
For a structural check in an environment that intentionally omits those SDKs:

```bash
agentic-rv validate deployment.yaml --skip-sdk-checks
```

Print the canonical, default-expanded deployment as JSON:

```bash
agentic-rv inspect deployment.yaml
```

Also resolve imports and require enabled SDKs:

```bash
agentic-rv inspect deployment.yaml --resolve-imports
```

All commands support `--compact` JSON output.

Validation resolves Python modules, checks callable signatures, resolves explicit
environment references, and checks optional dependencies. It does not invoke
monitor factories, open the trace, start monitors, or construct SDK clients.
Importing a Python module can execute that module's top-level code, so validation
is not a security sandbox.

## Complete shape

This template shows every configuration area. Required fields are called out in
the field tables that follow.

```yaml
schema_version: agentic-rv.deployment/v1

runtime:
  trace:
    enabled: false
    flush_each_record: true
  policy:
    strategy: deny_overrides
    failure_mode: closed
    reject_reaction: block
    optional_reject_reaction: log
    observe_reaction: log
    permit_reaction: allow
    unsupported_fallback: escalate
    posthoc_reject_reaction: escalate
    posthoc_error_reaction: log
    allow_replacement_proposals: false
    # replacement_validator: my_project.policy:validate_replacement
  # advisory_handler: my_project.operations:handle_advisory

monitors:
  - id: action-policy
    implementation:
      type: python
      factory: agentic_rv.examples.monitor_stub:create_action_monitor
      kwargs:
        blocked_actions: [delete_database]
    subscriptions: [demo.action]
    projection:
      include:
        - event_id
        - sequence
        - kind
        - phase
        - classification
        - scope.trace_id
        - scope.run_id
        - payload.action
      exclude: []
      redact: {}
      allow_all: false
      mask: "***"
    # abstraction: my_project.abstractions:to_monitor_input
    normalizer:
      type: mapping
      mapping:
        permit: permit
        reject: reject
    mode: synchronous
    mandatory: true
    deadline_ms: 200
    priority: 100
    allowed_reactions: [block, log]
    input_domain: structured
    queue_size: 0

adapters:
  langgraph:
    enabled: false
    adapter_id: application-graph
    decision_timeout_ms: 250
  mcp:
    enabled: false
    adapter_id: application-mcp
    decision_timeout_ms: 250
    mode: interposing
  a2a:
    enabled: false
    adapter_id: application-a2a
    decision_timeout_ms: 250
    mode: interposing
  custom:
    - id: demo
      factory: my_project.adapters:DemoAdapter
      kwargs:
        adapter_id: application-demo
        decision_timeout_ms: 250
      enabled: true
```

The repository's
[`examples/langgraph_quickstart/deployment.yaml`](../examples/langgraph_quickstart/deployment.yaml)
is a runnable, fully explicit LangGraph example. The
[`examples/`](../examples/) directory contains focused deployments for the
monitor pipeline, replacement, tracing/replay, HTTP, MCP, A2A, and custom
adapters.

## Top-level fields

| Field | Required | Default | Meaning |
| --- | --- | --- | --- |
| `schema_version` | yes | none | Must be `agentic-rv.deployment/v1`. |
| `runtime` | no | default runtime | Trace, policy, and advisory handling. |
| `monitors` | no | `[]` | Ordered monitor registrations. |
| `adapters` | no | built-ins disabled, no custom adapters | Adapter construction settings. |

An empty monitor list is valid. A decision with no applicable synchronous monitor
uses `permit_reaction`.

## Runtime

### `runtime.trace`

| Field | Type | Default | Constraints |
| --- | --- | --- | --- |
| `enabled` | boolean | `false` | Enables JSONL audit output. |
| `path` | string or null | null | Required exactly when enabled. |
| `flush_each_record` | boolean | `true` | Flush after every complete JSON line. |

```yaml
runtime:
  trace:
    enabled: true
    path: traces/run-001.jsonl
    flush_each_record: true
```

For a file-backed deployment, a relative trace path is resolved relative to the
configuration file. For `Deployment.from_spec()` without a source path, it is
resolved relative to the current working directory.

The declarative writer creates parent directories and opens the output in
exclusive-create mode. It refuses to overwrite or append to an existing file.
Choose a unique path per run.

Trace records contain raw canonical events **before monitor projection** and can
also contain native verdicts, diagnostics, and replacement proposals. Projection
does not redact the audit file.

### `runtime.policy`

| Field | Type | Default |
| --- | --- | --- |
| `strategy` | policy strategy | `deny_overrides` |
| `failure_mode` | failure mode | `closed` |
| `reject_reaction` | reaction | `block` |
| `optional_reject_reaction` | reaction | `log` |
| `observe_reaction` | reaction | `log` |
| `permit_reaction` | reaction | `allow` |
| `unsupported_fallback` | reaction | `escalate` |
| `posthoc_reject_reaction` | reaction | `escalate` |
| `posthoc_error_reaction` | reaction | `log` |
| `allow_replacement_proposals` | boolean | `false` |
| `replacement_validator` | import target or null | null |

Policy strategies:

- `deny_overrides`: a mandatory reject wins; mandatory failures use failure
  policy.
- `unanimous`: every applicable mandatory monitor must permit.
- `priority`: the first response after mandatory status, descending numeric
  priority, and monitor-ID tie-breaking decides.

Failure modes:

- `closed`: use `reject_reaction`;
- `open`: use `permit_reaction`;
- `observe_only`: use `observe_reaction`.

Supported reaction values are:

```text
allow
log
block
pause
request_approval
replace
escalate
abort
compensate
```

These are backend-neutral policy values, not promises that every adapter can
implement them. The chosen candidate is constrained by monitor authorization and
the active event's supported reaction set.

`posthoc_reject_reaction` and `posthoc_error_reaction` govern observation,
asynchronous, and late results. They are constrained by each event's
`posthoc_reactions`; canonical events default to `log` only.

#### Replacement validator

Replacement is disabled unless all required controls are present:

```yaml
runtime:
  policy:
    reject_reaction: replace
    allow_replacement_proposals: true
    replacement_validator: my_project.policy:validate_replacement
```

The callable must accept two positional arguments:

```python
def validate_replacement(event, proposal):
    # Reject unsafe or incorrectly shaped data by raising.
    return validated_proposal
```

It receives trusted `CanonicalEvent` data plus untrusted monitor proposal data.
Its returned JSON-compatible value is passed to the adapter only if the decisive
monitor authorizes `replace` and the decision boundary supports it. Validation
failure falls back to `reject_reaction`, followed by normal authorization and
capability negotiation. If `reject_reaction` is itself `replace`, the concrete
fallback is `block`; this prevents an internally inconsistent `replace` decision
without a replacement payload. Authorize `block` on the decisive monitor when
that fallback must remain preventive.

### `runtime.advisory_handler`

```yaml
runtime:
  advisory_handler: my_project.operations:handle_advisory
```

The callable must accept `(event, decision)` and may be synchronous or
asynchronous:

```python
async def handle_advisory(event, decision) -> None:
    # Send a page, schedule compensation, or update application state.
    ...
```

It is called for selected post-hoc decisions, not permits. Synchronous handlers
run off the private runtime loop; async handlers are awaited by the monitor worker.
Failure is logged and degrades runtime state.

The handler supplies the application-specific effect. Merely selecting
`escalate`, `pause`, or `compensate` does not contact an operator, pause an agent,
or run compensation automatically. Post-hoc handling cannot retroactively prevent
the event that produced it.

## Monitors

Each `monitors` item has:

| Field | Required | Default | Meaning |
| --- | --- | --- | --- |
| `id` | yes | none | Unique non-empty deployment-local identifier. |
| `implementation` | yes | none | Python factory or HTTP endpoint. |
| `subscriptions` | yes | none | Non-empty list of shell-style event-kind patterns. |
| `projection` | no | safe envelope fields | Monitor-specific selection/redaction. |
| `abstraction` | no | identity | One-argument import target run after projection. |
| `normalizer` | no | `common` | Native-to-common verdict mapping. |
| `mode` | no | `synchronous` | `synchronous` or `asynchronous`. |
| `mandatory` | no | `true` | Whether an applicable reject/failure is mandatory policy input. |
| `deadline_ms` | no | null | Positive per-invocation monitor budget. |
| `priority` | no | `0` | Integer ranking; larger ranks first. |
| `allowed_reactions` | no | every reaction | Authority granted to this monitor. |
| `input_domain` | no | `structured` | Descriptive monitor-input label. |
| `queue_size` | no | `0` | Pending delivery bound; zero is unbounded. |

Monitor IDs must be unique. Subscription and projection lists cannot contain
duplicates. `subscriptions` use Python-style case-sensitive shell matching, so
`mcp.*` matches `mcp.tool.call` and `mcp.resource.read`.

`input_domain` is metadata in the current release; it does not validate
abstraction output.

### Python implementation

```yaml
implementation:
  type: python
  factory: my_project.monitors:create_monitor
  kwargs:
    specification: properties/agent.smv
    options:
      strict: true
    token:
      $env: MONITOR_TOKEN
```

| Field | Required | Default |
| --- | --- | --- |
| `type` | yes | none; must be `python` |
| `factory` | yes | none; `package.module:attribute` |
| `kwargs` | no | `{}` |

Keyword arguments may contain nested JSON values and explicit environment
references. The factory invocation signature is checked during validation, but
the factory is called only when the runtime is materialized. It must be
synchronous and return a callable or object with `evaluate(request)`.

### HTTP implementation

```yaml
implementation:
  type: http
  url: https://monitor.example.org/evaluate
  headers:
    authorization:
      $env: MONITOR_TOKEN
      prefix: "Bearer "
  timeout_seconds: 5.0
  retries: 0
  retry_backoff_seconds: 0.1
  verify_tls: true
  allow_insecure_http: false
  max_response_bytes: 1048576
```

| Field | Required | Default | Constraints |
| --- | --- | --- | --- |
| `type` | yes | none | Must be `http`. |
| `url` | yes | none | Absolute `https://` URL, or explicitly allowed `http://`. |
| `headers` | no | `{}` | Literal strings or `$env` objects. |
| `timeout_seconds` | no | `5.0` | Positive finite number. |
| `retries` | no | `0` | Non-negative integer. |
| `retry_backoff_seconds` | no | `0.1` | Non-negative finite number. |
| `verify_tls` | no | `true` | Disabling verification is unsafe. |
| `allow_insecure_http` | no | `false` | Must be true for clear HTTP. |
| `max_response_bytes` | no | `1048576` | Positive integer. |

The client sends `agentic-rv.monitor-request/v1` and requires an
`agentic-rv.monitor-result/v1` reply. See
[Monitor authoring](monitor-authoring.md#http-monitor-protocol).

Redirects are disabled. The remaining overall decision budget caps HTTP timeout,
retry, and backoff work.

## Projection

Without a `projection` block, a monitor receives:

```yaml
projection:
  include:
    - event_id
    - sequence
    - kind
    - phase
    - classification
    - scope.trace_id
    - scope.run_id
  exclude: []
  redact: {}
  allow_all: false
  mask: "***"
```

No payload or correlation data is included by default.

Paths are dot-separated. `*` matches all mapping keys or list items at one level,
and a numeric segment selects a list index:

```yaml
projection:
  include:
    - payload.messages.*.role
    - payload.messages.*.content
    - metadata.tags.0
  exclude:
    - payload.messages.*.debug
  redact:
    payload.messages.*.content: mask
    metadata.user_email: hash
  mask: "[REDACTED]"
```

Selection happens first, then exclusions, then redactions. Supported redaction
strategies:

| Strategy | Result |
| --- | --- |
| `drop` | Remove a mapping key; replace a selected list slot with null. |
| `mask` | Replace with the configured mask string. |
| `hash` | Replace with deterministic unsalted SHA-256 text. |

To begin with the complete canonical event:

```yaml
projection:
  allow_all: true
  include: []
  exclude: [metadata.secret]
  redact:
    payload.user_id: hash
```

`allow_all: true` and a non-empty `include` are mutually exclusive. This mode
should be exceptional because it expands data exposure as adapters add fields.

## Abstraction

```yaml
abstraction: my_project.abstractions:to_propositions
```

The callable must accept one positional argument: the projected mapping. It may
return any JSON-compatible value. Returning `None`/null has special epsilon
semantics: this event produces no monitor symbol, so the runtime sends no request
and receives no policy contribution from that registration. The identity
abstraction is used when omitted.

Projection is applied before abstraction. The callable should be deterministic,
fast, and designed for its declared `input_domain`. An exception becomes a monitor
error contribution.

Subscription matching and projection/abstraction jointly define applicability.
`mandatory: true` applies only to an applicable synchronous contribution. If every
synchronous monitor yields epsilon at a decision, policy selects
`permit_reaction` through the “no synchronous monitor applies” path.

## Normalizers

### Common verdicts

```yaml
normalizer:
  type: common
```

Accepts only `permit`, `reject`, `inconclusive`, or `error`.

### Mapping

String-key shorthand:

```yaml
normalizer:
  type: mapping
  mapping:
    ok: permit
    bad: reject
```

Arbitrary JSON-native values:

```yaml
normalizer:
  type: mapping
  entries:
    - {native: 0, verdict: permit}
    - {native: 1, verdict: reject}
    - {native: null, verdict: inconclusive}
```

Exactly one of `mapping` or `entries` is required. Native values must be unique
after canonical JSON conversion.

### Threshold

```yaml
normalizer:
  type: threshold
  inconclusive_at: 0.5
  reject_at: 0.8
```

Values below the first threshold permit, values from the first threshold up to
the reject threshold are inconclusive, and values at or above the reject threshold
reject. Values must be numeric, finite, and not booleans.

## Adapters

All built-in adapters default to disabled. The custom adapter list defaults to
empty.

### LangGraph

```yaml
adapters:
  langgraph:
    enabled: true
    adapter_id: application-graph
    decision_timeout_ms: 1000
```

| Field | Default |
| --- | --- |
| `enabled` | `false` |
| `adapter_id` | null, resolved by the adapter to `langgraph` |
| `decision_timeout_ms` | `1000` |

LangGraph mode is selected by how the application uses the adapter: the callback
handler is passive, while graph and tool wrappers interpose.

### MCP and A2A

```yaml
adapters:
  mcp:
    enabled: true
    adapter_id: application-mcp
    decision_timeout_ms: 1000
    mode: interposing
  a2a:
    enabled: true
    adapter_id: application-a2a
    decision_timeout_ms: 1000
    mode: passive
```

| Field | Default | Notes |
| --- | --- | --- |
| `enabled` | `false` | Construction only; wrapping remains explicit. |
| `adapter_id` | null | Resolves to `mcp` or `a2a`. |
| `decision_timeout_ms` | `1000` | Positive overall adapter budget. |
| `mode` | null | Constructor default is interposing. |
| `interpose` | null | Boolean alias for compatibility. |

Use either `mode: interposing|passive` or `interpose: true|false`. If both are
present, they must agree. Prefer `mode` in new configurations.

Enabling an adapter does not instrument an SDK globally. The application must
retrieve it from `Deployment` and wrap the concrete graph/session/client or install
the callback/interceptor. See [Adapters](adapters.md).

### Custom adapters

```yaml
adapters:
  custom:
    - id: my-agent
      factory: my_project.adapters:MyAgentAdapter
      kwargs:
        adapter_id: application-agent
        decision_timeout_ms: 500
        endpoint:
          $env: AGENT_ENDPOINT
      enabled: true
```

| Field | Required | Default | Notes |
| --- | --- | --- | --- |
| `id` | yes | none | Unique lookup key; `langgraph`, `mcp`, and `a2a` are reserved. |
| `factory` | yes | none | Importable synchronous class/factory. |
| `kwargs` | no | `{}` | Nested config values and explicit `$env` references. |
| `enabled` | no | `true` | Disabled entries remain declared but cannot be retrieved. |

Deployment always injects `runtime=<shared Runtime>` when invoking the factory, so
`kwargs.runtime` is forbidden. Validation checks that the factory accepts
`runtime` plus configured keyword arguments without invoking it. Runtime
materialization is still separate from adapter materialization; the factory runs
when `get_adapter(id)` or `deployment.adapters` first requests the enabled custom
adapter.

The factory must be synchronous and return an instance satisfying the structural
`agentic_rv.protocols.SystemAdapter` contract:

- `runtime` is the exact shared `Runtime` injected into the factory;
- `adapter_id` and `adapter_type` are non-empty strings used in canonical event
  sources;
- `capabilities(event)` accepts one `CanonicalEvent` and returns a
  `frozenset[Reaction]`.

The deployment `id` is a lookup key and may intentionally differ from the
returned instance's canonical `adapter_id`. Agentic-RV checks the structural
attributes and callable signature when the adapter is first materialized; it
does not invoke `capabilities` during construction. Subclassing `BaseAdapter`
supplies this contract, canonical event construction, and runtime helpers, but
is not required. Declarative construction does not automatically route
application operations through the returned instance.

## Explicit environment values

Agentic-RV never interpolates arbitrary strings. Environment values use a
dedicated object:

```yaml
headers:
  authorization:
    $env: API_TOKEN
    prefix: "Bearer "
    suffix: ""
```

This is supported recursively in Python monitor and custom adapter `kwargs`, and
directly in HTTP monitor headers. `$env`, `prefix`, and `suffix` are the only keys
in an environment reference.

The environment is snapshotted when `Deployment` is constructed. A missing
variable is reported by `validate()` or when the runtime resolves that value.
The variable's value is not included in `inspect` output, but it is passed to the
user factory or HTTP client and remains sensitive process data.

Plain strings such as `"${API_TOKEN}"` remain literal strings.

## Loading and lifecycle semantics

```python
from agentic_rv import Deployment

deployment = Deployment.load("deployment.yaml")  # parse only
report = deployment.validate()                   # imports/signatures/env/SDKs

with deployment:                                 # build and start monitors
    langgraph_adapter = deployment.langgraph     # build this adapter if enabled
```

Important boundaries:

- `Deployment.load()` reads and strictly parses the document.
- `deployment.runtime` materializes monitor factories, policy, advisory handler,
  and trace writer, but runtime workers start when a runtime operation or explicit
  start occurs.
- entering the deployment context materializes and starts the runtime eagerly;
- `deployment.adapters` materializes all enabled adapters;
- `deployment.langgraph`, `.mcp`, `.a2a`, or `get_adapter(name)` materializes one;
- context exit closes a materialized runtime;
- merely setting `enabled: true` does not patch any external object.

Prefer the context manager before installing wrappers so monitor startup errors are
reported before live operations and the first decision does not spend its budget
on ordinary lazy startup.

## Programmatic construction

Typed and mapping construction use the same schema rules:

```python
from agentic_rv import Deployment

deployment = Deployment.from_spec(
    {
        "schema_version": "agentic-rv.deployment/v1",
        "monitors": [],
        "adapters": {},
    }
)
```

The public typed root is `DeploymentSpec`. Configuration objects are immutable
after parsing, and JSON-like values are recursively frozen.

For lower-level embedding, construct `MonitorRegistration`, `DecisionPolicy`, and
`Runtime` directly. That path exposes programmatic facilities such as a custom
audit writer, event-only trace transform, and explicit shutdown timeout that the
declarative schema does not expose.

## Common configuration mistakes

- **The monitor factory cannot be imported:** install its package; do not rely on
  the configuration directory changing `sys.path`.
- **Validation asks for an unused SDK:** disable that adapter or use
  `--skip-sdk-checks` only for a structural/preparation environment.
- **A monitor sees no payload:** add the exact payload paths to its projection.
- **`allow_all` is rejected:** set `include: []` explicitly or omit `allow_all`
  and enumerate fields.
- **A fail-closed policy logs:** inspect monitor `allowed_reactions` and the
  adapter decision point's supported reactions; failure intent is
  capability-constrained.
- **The trace path already exists:** choose a new per-run path. Declarative output
  never overwrites.
- **A remote service returns the wrong schema:** it must return
  `agentic-rv.monitor-result/v1`, not the normalized response schema.
- **A passive adapter does not block:** passive boundaries create observations, not
  held decisions.
- **A custom adapter is never constructed:** retrieve its configured `id` through
  `deployment.get_adapter(id)` or materialize `deployment.adapters`.
- **An advisory reaction has no external effect:** configure
  `runtime.advisory_handler` and implement that effect in the application.
