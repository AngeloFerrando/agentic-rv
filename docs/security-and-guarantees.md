# Security and guarantees

Agentic-RV provides explicit mediation mechanics, not a security sandbox. Its
strongest claim is conditional prevention at an instrumented pre-effect boundary.
Every deployment should define its trusted computing base, data policy, failure
policy, and adapter coverage before interpreting a monitor reject as an enforced
safety property.

## Assurance boundary

Agentic-RV can prevent a pending operation only when all of these conditions hold:

1. the application invokes an Agentic-RV interposing wrapper;
2. the wrapper creates a decision event before the relevant side effect;
3. the operation remains suspended while the runtime selects a decision;
4. the monitor observes enough authorized data to evaluate the intended property;
5. policy selects a preventive reaction under the configured deadline/failure
   semantics;
6. the monitor registration authorizes that reaction;
7. the adapter advertises and faithfully implements that reaction;
8. the intervention succeeds before downstream dispatch.

If any condition is absent, the available guarantee is weaker: detection,
auditing, advisory routing, or no coverage.

| Situation | Prevention claim |
| --- | --- |
| Wrapped tool/client/graph call, decision before dispatch, supported block | Conditional pre-effect prevention |
| Replacement with user validator and adapter-supported shape | Conditional safe substitution |
| Passive callback, completion, stream update, error, or cancellation | Detection/audit only |
| Asynchronous or late monitor response | Post-hoc advisory only |
| Unwrapped SDK object or method delegated outside explicit coverage | No Agentic-RV coverage |
| Remote agent/tool internals | Boundary traffic only |
| Offline replay | Re-evaluation only; no historical intervention |

Agentic-RV checks protocol and policy invariants. It does not prove a monitor
implements its specification, a specification expresses the intended property,
an abstraction preserves relevant semantics, or an adapter encloses every side
effect.

## Trusted computing base

For a prevention claim, trust at least:

- the Agentic-RV runtime, policy, canonical models, and selected built-in adapter;
- the application code that installs and continues to use the wrapper;
- the deployment configuration and its storage/distribution path;
- each configured projection and native-verdict normalizer;
- the monitor implementation or remote monitor service;
- Python monitor factories and custom adapter factories;
- configured abstraction, replacement-validator, and advisory-handler callables;
- the Python interpreter and relevant optional SDK;
- the host process, operating system, network path, and audit storage.

### Configured Python is trusted code

`module:callable` targets are ordinary Python imports. Validation does not invoke
monitor or adapter factories, but resolving a target imports its module and
therefore executes module top-level code.

When the runtime is materialized:

- Python monitor factories run in the application process;
- custom adapter factories run in the application process with the runtime
  injected;
- projection/abstraction and normalization execute in runtime processing;
- replacement validators run during policy selection;
- advisory handlers can perform external effects;
- monitor lifecycle/evaluation code runs in the same process.

These callables can read process environment, files, network credentials, and
application modules or perform arbitrary side effects. Per-monitor projection is
an interface-level least-privilege control for cooperative code, not isolation
from a malicious in-process plugin.

Use process/container isolation and OS-level credentials if the monitor or adapter
author is not fully trusted. An HTTP monitor separates execution processes, but the
remote service and network still receive the request envelope and projected data.

## Data exposure

### Monitor request envelope

Projection controls `MonitorRequest.observation`, not every request-envelope
field. A matching monitor also receives:

- `monitor_id`;
- canonical `event_id` and `sequence`;
- the authorized projected `trace_id`, or null;
- whether the event is a decision;
- whether delivery is offline;
- the absolute decision deadline, when present;
- the monitor request schema version.

Plan for these identifiers and timing data to be disclosed to the monitor.
`MonitorRequest.trace_id` is derived only from the projected
`scope.trace_id`: excluding or dropping it yields null, while masking or hashing
propagates the redacted string.

### Default projection

The default observation includes only:

```text
event_id
sequence
kind
phase
classification
scope.trace_id
scope.run_id
```

Payload, metadata, full scope, source, correlation, reaction capabilities, and
decision metadata are not included by default. This is a safer starting point but
rarely sufficient for a substantive monitor; expand it field by field.

Use `include` rather than `allow_all` so future adapter fields do not silently
expand disclosure. Review wildcard paths against representative payloads.

### Redaction

- `drop` removes a field from the projected view;
- `mask` hides the value but preserves its presence;
- `hash` uses deterministic, unsalted SHA-256.

Hashing is pseudonymization, not anonymization. Names, small identifiers, common
prompts, status values, and other low-entropy data may be recovered by guessing.
Use a keyed application-side transform when that threat matters.

Abstraction runs after projection, so a well-behaved abstraction cannot recover
omitted fields from its argument. Because it is trusted in-process Python, it can
still read unrelated process state directly.

### Audit trace

The JSONL trace records the **raw canonical event before monitor projection**.
It may contain prompts, messages, tool arguments/results, resources, exception
text, correlation identifiers, monitor diagnostics, native verdicts, and
replacement proposals.

Agentic-RV does not declaratively provide:

- encryption at rest;
- cryptographic signing or tamper evidence;
- field redaction for all trace record types;
- access control;
- rotation, retention, deletion, or secure erasure;
- log shipping or backup policy.

Protect the trace separately. Do not infer trace safety from monitor projection.
The programmatic writer's `event_transform` affects event records only and is not
a complete response/decision scrubber.

## Prevention versus post-hoc action

`posthoc_reject_reaction` and `posthoc_error_reaction` select advisory decisions
for observation, asynchronous, and late results. The event's own
`posthoc_reactions` further limits the selected value. The default event allows
`log` only.

`runtime.advisory_handler` can translate a post-hoc decision into an
application-specific effect:

```yaml
runtime:
  advisory_handler: my_project.operations:handle_advisory
```

The handler may page an operator, mark a session, request future cancellation, or
schedule compensation. Agentic-RV does not implement those external semantics
automatically. Even a successful compensation is a new action; it is not evidence
that the original operation was prevented.

Be cautious about recursive instrumentation: if an advisory handler calls another
wrapped agent operation, that new operation creates its own canonical events and
policy decisions.

## Failure policy is capability-constrained

`failure_mode: closed` means that a mandatory timeout, error, no-verdict,
inconclusive result, desynchronization, or overall deadline expiry selects
`reject_reaction`. It does not guarantee that every boundary physically blocks.

The candidate must also:

1. be authorized by the decisive monitor registrations;
2. be supported by the decision event;
3. be applied successfully by the adapter.

If unsupported, policy follows deterministic fallback selection. A boundary that
supports only `allow` and `log` cannot be made preventive by naming `block` in
configuration.

For a strong fail-closed deployment:

- set `failure_mode: closed`;
- set a preventive `reject_reaction`;
- include that reaction in every decisive monitor's `allowed_reactions`;
- use an interposing boundary that advertises it;
- test monitor timeout, startup error, normalization error, queue gap, and deadline
  expiry;
- treat adapter application failure as a deployment incident.

Optional monitor rejects use `optional_reject_reaction`; they do not become
mandatory merely because the reaction is strong.

A projection or abstraction returning `None` has deliberate epsilon/no-symbol
semantics and creates no contribution at all. `mandatory: true` does not turn that
skip into a failure. Review abstraction filtering carefully: if every synchronous
monitor yields epsilon for a decision, policy selects `permit_reaction` because no
synchronous monitor applies.

## Deadlines are not hard real-time

The adapter's `decision_timeout_ms` becomes the overall decision budget. It is
captured before lazy runtime startup and includes:

- runtime/monitor startup when not pre-warmed;
- sequence and trace work;
- subscription matching;
- projection and abstraction;
- monitor queue wait and evaluation;
- normalization and arbitration;
- replacement validation;
- Python and operating-system scheduling.

Expiration forces explicit failure-mode selection, including when a permissive
result was computed after the deadline.

This provides deterministic policy semantics around observed expiry, not a
hard-real-time upper bound. Arbitrary synchronous Python cannot be forcibly
terminated safely. A timed-out plugin thread may continue, and its monitor worker
waits for completion before the next event to preserve state order.

Enter the `Deployment` context before serving traffic so normal monitor startup is
complete. Keep online abstractions, validators, handlers, and monitors bounded.
Apply independent process/network timeouts around the application operation if a
strict service-level bound is required.

## Resource exhaustion and availability

### Queues

`queue_size: 0` is unbounded. A monitor slower than the event rate can consume
unbounded memory.

A positive queue size bounds memory but can overflow. Overflow drops that
monitor's delivery and marks it desynchronized; subsequent live matching events
produce errors until recovery. `reset_monitors()` clears the runtime flag, but is
safe only when the monitor's reset hook reconstructs or intentionally rebaselines
a valid live state. Otherwise stop or replace the live runtime. Offline replay can
evaluate a complete prefix but deliberately cannot resume live traffic. This
protects state-prefix integrity but can turn sustained load into fail-closed denial
of service.

Choose queue and failure policy together. Monitor runtime stats and audit
`monitor_dropped_deliveries`.

### Python plugins

- factories have no declarative construction timeout;
- projection and abstraction run in the ordered ingestion path;
- synchronous evaluation/lifecycle code uses daemon threads but cannot be safely
  killed;
- a non-cooperative close can exceed useful shutdown expectations even though
  runtime waiting is bounded;
- exceptions become policy/audit failures but cannot undo arbitrary plugin side
  effects.

For untrusted or potentially non-terminating monitors, prefer an isolated service
with process-level resource limits.

### HTTP monitors

The client bounds response size, total timeout/retry budget, retry count, and
backoff. It does not independently cap the outbound request body beyond what the
configured projection/abstraction produces. Bound projected data and server
resources.

Redirects are disabled. Malformed envelopes, wrong IDs/schema, wrong content
type, and oversized responses fail the monitor contribution.

## HTTP transport and credentials

Production HTTP monitors should use authenticated HTTPS:

```yaml
implementation:
  type: http
  url: https://monitor.example.org/evaluate
  headers:
    authorization:
      $env: MONITOR_TOKEN
      prefix: "Bearer "
  verify_tls: true
  allow_insecure_http: false
```

Clear HTTP requires `allow_insecure_http: true`; keep it restricted to local
development. `verify_tls: false` disables certificate validation and permits
man-in-the-middle attacks.

Agentic-RV does not choose an authentication scheme, pin certificates, rotate
tokens, or authorize server-side callers. Use least-privilege credentials and
protect them through the environment/secret manager. The deployment snapshots
environment values at construction.

Literal or resolved HTTP headers are hidden from the `HTTPMonitor` dataclass
representation, but user modules, debuggers, memory dumps, and network tooling may
still expose them.

## Replacement security

Replacement proposals cross from a monitor into an executable operation. They are
disabled by default for good reason.

Enable only with all of:

- a narrowly scoped monitor `allowed_reactions: [replace, ...]`;
- a policy that enables proposals;
- a trusted two-argument replacement validator;
- an adapter boundary with a documented replacement shape;
- tests proving caller-controlled fields cannot escape validation.

Treat every proposal as untrusted. Validate type, schema, ranges, destination,
tool identity, authorization, and semantic constraints. Return a newly constructed
safe value; do not mutate or blindly forward a monitor mapping.

If validation fails or no proposal is available, policy falls back to the
configured reject reaction. When that reaction is itself `replace`, Agentic-RV
uses `block` so a replace decision can never lack a payload. Include `block` in
the decisive monitor's authority and verify adapter support when this fallback
must remain preventive.

Do not interpret proposal strings as code, shell commands, filesystem paths, or
URLs without domain-specific allowlists.

## Adapter coverage and bypass

An adapter is not a global reference monitor:

- a developer can retain and call the unwrapped graph/session/client;
- proxy `__getattr__` delegates methods outside explicit coverage;
- callbacks may be disabled or omitted by application configuration;
- remote agent and tool behavior is opaque;
- side effects performed while constructing arguments occur before the wrapper;
- another thread/process can use a different path.

Make wrapper installation part of application composition, remove direct access to
the underlying client where practical, and test the actual production call path.
A declarative custom adapter simplifies construction but does not automatically
route application calls through its methods.

## Configuration and supply-chain controls

Configuration is strict and safely parsed, but it intentionally names executable
Python:

- protect deployment files from unauthorized modification;
- pin Agentic-RV, monitor, adapter, and optional SDK versions;
- review every import target and package source;
- avoid writable/untrusted directories on `sys.path`;
- run validation in the same built artifact/environment used for deployment;
- disable unused built-in and custom adapters;
- keep `$env` references out of fields that do not need secrets;
- do not commit traces, tokens, generated monitor state, or private specifications.

YAML uses a safe loader and rejects duplicate keys. JSON also rejects duplicate
keys. These parsing controls do not make referenced code trustworthy.

## Replay security

Trace replay feeds recorded event data into current projection, abstraction, and
monitor code:

- treat an imported trace as untrusted structured input;
- validate its origin, size, schema, unique IDs, and sequence;
- run replay monitors in an appropriately isolated environment;
- remember that diagnostics and outputs may contain attacker-controlled trace
  values;
- never interpret replay as proof of the historical intervention;
- do not use `--no-reset` unless monitor state is intentionally prepared.

The CLI disables configured output tracing during replay to avoid mixing new
responses with the recorded live event stream.

## Deployment checklist

Before claiming enforcement:

- [ ] Identify each protected side effect and the exact wrapper before it.
- [ ] Confirm production code cannot accidentally use the original unwrapped object.
- [ ] Enumerate the boundary's supported reactions.
- [ ] Review monitor subscriptions and every disclosed projection/envelope field.
- [ ] Validate monitor semantics on representative and adversarial inputs.
- [ ] Exercise reject, exception, no-verdict, timeout, late completion, and queue overflow.
- [ ] Verify fail-open/closed/observe-only outcomes with actual adapter capabilities.
- [ ] Pre-start the deployment and measure end-to-end decision latency.
- [ ] Constrain and authenticate HTTP monitors, if used.
- [ ] Audit replacement validators and post-hoc handlers as privileged code.
- [ ] Protect configuration, dependencies, environment secrets, and raw trace files.
- [ ] Test shutdown and recovery from monitor desynchronization.
- [ ] Record the exact component versions used for research evaluation.
- [ ] State unwrapped, delegated, callback-only, remote, and post-hoc limitations.

## Responsible claim language

Accurate:

> The wrapped MCP `call_tool` boundary withheld wire dispatch until the mandatory
> monitor permitted or the 250 ms budget selected fail-closed `block`; a block was
> applied before calling the session.

Too broad:

> Agentic-RV prevents unsafe agent behavior.

Accurate:

> LangGraph callbacks and asynchronous monitors detected and audited the observed
> violation; the configured handler scheduled compensation after the event.

Too broad:

> The monitor retroactively blocked the completed graph action.

The implementation's value is precisely this explicit boundary: it makes the
difference between observation, decision, capability, policy intent, and applied
intervention visible and auditable.
