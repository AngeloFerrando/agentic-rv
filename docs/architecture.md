# Architecture

Agentic-RV is a mediation layer between agentic systems and independently
developed runtime monitors. Its core design constraint is that neither side needs
to adopt the other's data model:

- adapters know framework or protocol operations, but not monitor formalisms;
- monitors know their projected observation domain, but not agent SDK objects;
- policy knows normalized verdicts and available reactions, but not how either
  side produced them.

This document describes the implemented component model and its online and offline
semantics. It is also the reference for deciding where a new integration belongs.

## Design goals

The implementation aims to provide:

- a versioned, open canonical event envelope across heterogeneous agent systems;
- total event sequencing within one `Runtime`;
- serial delivery to each stateful monitor;
- explicit, least-privilege monitor views;
- user-defined abstraction and native-verdict normalization;
- deterministic multi-monitor arbitration;
- capability-aware intervention at real pre-effect control points;
- passive telemetry where interposition is unavailable or undesirable;
- auditable monitor responses and decisions;
- offline re-evaluation of recorded canonical events;
- optional SDK integrations that do not become core dependencies.

It intentionally does not define a specification language, synthesize monitors,
verify monitor correctness, discover every side effect automatically, or claim
hard real-time behavior.

## Component model

```mermaid
flowchart TB
    subgraph Agent["Agentic system"]
        F["Framework / protocol"]
        O["Potential operation"]
    end

    subgraph Integration["System integration"]
        A["Adapter"]
        C["Scope + correlation context"]
    end

    subgraph Core["Agentic-RV core"]
        R["Runtime<br/>sequence + route"]
        Q["One serial queue<br/>per monitor"]
        P["Projection"]
        B["Abstraction"]
        N["Normalizer"]
        D["Decision policy"]
        W["Audit writer"]
    end

    subgraph User["User-owned verification"]
        M["Monitor<br/>sync or async<br/>Python or HTTP"]
    end

    F --> A
    C <--> A
    A -->|"CanonicalEvent"| R
    R --> W
    R --> P --> B --> Q --> M --> N
    N -->|"MonitorResponse"| D
    N --> W
    D --> W
    D -->|"Decision"| A
    A -->|"allow / replacement"| O
    A -->|"block"| X["No dispatch"]
```

### Adapter

An adapter is the only component that understands a concrete agent framework or
protocol. It has four responsibilities:

1. construct canonical events with meaningful `kind`, `phase`, scope, correlation,
   payload, and metadata;
2. distinguish passive observations from operations that are still controllable;
3. advertise only the reactions available at a decision point;
4. faithfully apply the selected reaction and record the intervention outcome.

The built-in adapters use duck typing at their public boundaries. This keeps the
core importable without optional SDKs and helps preserve compatible SDK objects.

### Canonical event

`CanonicalEvent` is the common, versioned envelope. It separates:

- event identity and runtime sequence;
- adapter source;
- semantic `kind` and lifecycle `phase`;
- observation versus decision classification;
- execution `Scope`;
- causal and protocol `Correlation`;
- JSON-compatible payload and metadata;
- post-hoc reaction capabilities;
- decision-time capabilities and deadline, when applicable.

The schema is open at the event-taxonomy level: a custom adapter may introduce
new event kinds without changing the core. Monitor subscriptions use
case-sensitive shell-style patterns over `kind`.

### Projection and abstraction

Projection is the authorization boundary. Each matching monitor receives a
separately selected and redacted view of the canonical event. The safe default
contains only:

```text
event_id
sequence
kind
phase
classification
scope.trace_id
scope.run_id
```

Payload, metadata, full scope, correlation, source, deadlines, and reaction
capabilities are absent unless explicitly included or `allow_all` is enabled.

An optional abstraction runs **after** projection. It accepts the projected
mapping and returns a JSON-compatible monitor observation, such as an atomic
proposition set, a token, a numerical vector, or a domain-specific structure.
Because abstraction is downstream of projection, it cannot recover fields that
were not authorized.

A programmatic projection or abstraction may return `None` as an epsilon/no-symbol
result. The runtime skips the monitor for that event: no request, response, or
policy contribution is created. Thus subscription matching plus the observation
function define applicability. A mandatory registration is mandatory only when it
produces an applicable synchronous contribution.

The `MonitorRequest.trace_id` convenience field is copied only from the authorized
projected `scope.trace_id`. Excluding or dropping that path yields null; masking or
hashing it propagates the redacted string.

### Monitor and normalizer

A monitor consumes a `MonitorRequest`. It may return:

- `None`, meaning no verdict;
- a raw JSON-compatible native verdict; or
- `MonitorResult`, containing a native verdict plus diagnostics, a replacement
  proposal, and optional finality.

The normalizer maps that native value into exactly one common verdict:
`permit`, `reject`, `inconclusive`, or `error`. This keeps policy independent of
formalism-specific domains such as booleans, risk scores, automaton states, or
named rule outcomes.

### Decision policy

Policy combines normalized synchronous responses. It accounts for:

- arbitration strategy;
- mandatory versus optional monitors;
- numeric priority;
- failure mode;
- monitor-authorized reactions;
- adapter-supported reactions;
- validated replacement proposals;
- overall deadline expiry;
- post-hoc reaction policy.

Policy selects a backend-neutral `Decision`. The adapter remains responsible for
turning that decision into a real system effect.

### Audit writer

The configured JSONL writer records raw canonical events, monitor responses, and
decisions. It is deliberately outside per-monitor projection: audit completeness
and monitor least privilege are different concerns. This makes the trace
sensitive and requires separate storage controls.

## Online control flow

### Held decision

An interposing adapter performs the following sequence:

```mermaid
sequenceDiagram
    participant App as Agent operation
    participant Adapter
    participant Runtime
    participant Monitor
    participant Policy

    App->>Adapter: invoke wrapped boundary
    Adapter->>Runtime: decide(CanonicalEvent)
    Note over Runtime: capture overall deadline before lazy startup
    Runtime->>Runtime: start if needed, assign sequence, audit raw event
    Runtime->>Runtime: match, project, abstract, enqueue
    Runtime->>Monitor: MonitorRequest(decision=true)
    Monitor-->>Runtime: native verdict / MonitorResult
    Runtime->>Runtime: normalize
    Runtime->>Policy: synchronous MonitorResponses
    Policy-->>Adapter: capability-constrained Decision
    alt allow or log
        Adapter->>App: dispatch original operation
    else replace
        Adapter->>App: dispatch validated replacement
    else block
        Adapter-->>App: raise OperationBlocked, no dispatch
    end
    Adapter->>Runtime: runtime.intervention outcome
```

The decision budget is captured at entry to `decide()` or `decide_sync()`.
Therefore lazy monitor startup, event sequencing, audit work, projection,
abstraction, queueing, evaluation, normalization, policy, and replacement
validation all consume the same budget. If the budget expires anywhere before a
permissive decision is selected, policy is rerun with explicit
`deadline_exceeded=True` and uses the configured failure mode.

Writing the finalized decision record and applying the adapter reaction happen
after selection and may add latency; the budget is not a hard end-to-end
real-time bound.

Entering a `Deployment` context starts its runtime eagerly, which normally removes
monitor startup from the first live decision. Calling `Deployment.load()` alone
still only parses configuration.

### Observation

An observation never holds a downstream operation:

1. the runtime assigns and audits its sequence;
2. matching deliveries are projected and enqueued;
3. `observe()` returns after enqueueing, without waiting for evaluation;
4. `publish()` additionally returns a concurrent future without waiting for event
   acceptance;
5. delivered monitor results are normalized and audited later;
6. delivered non-permit results enter the post-hoc policy path.

A projection or abstraction exception is audited as an error response. It
contributes to a synchronous held decision, but because no monitor delivery exists,
the passive/asynchronous preprocessing-error path does not invoke the advisory
handler.

This is the normal path for callbacks and completion, error, cancellation, stream,
checkpoint, or negotiated-capability events.

### Asynchronous monitor on a decision event

Monitor mode is separate from event classification. An asynchronous monitor still
receives decision events with `request.decision=True`, but it does not participate
in the held decision. Its eventual response is advisory. This is useful for
expensive monitoring that should see every canonical prefix without extending
online latency.

## Ordering and concurrency

One private asyncio loop owns runtime sequencing and monitor queues.

- Each accepted event receives one positive, monotonically increasing sequence.
- Event IDs must be unique within a live runtime.
- The sequence is the authoritative delivery order; timestamps are descriptive,
  not an ordering mechanism.
- Concurrent callers are ordered when their ingestion coroutines acquire the
  runtime's sequencing lock, not by an external distributed clock.
- Every monitor has its own queue and one worker, so calls to a particular monitor
  are serial and observe canonical sequence order.
- Different monitors may evaluate concurrently.
- Synchronous Python monitor and lifecycle functions run in daemon plugin threads
  so they do not block the runtime loop.
- The same stateful monitor object cannot be registered under multiple IDs.

A monitor-specific timeout does not permit the next event to overtake the timed-out
call. The timeout response is returned to online policy, but the worker waits for
the late computation to finish, audits its late result, and only then processes the
next queued event. This preserves stateful-prefix semantics.

### Queue overflow and desynchronization

`queue_size: 0` creates an unbounded queue. A positive value bounds pending
deliveries. If a bounded queue fills:

- the delivery is dropped for that monitor;
- an error contribution is recorded;
- the runtime marks that monitor desynchronized;
- later matching live deliveries produce error contributions without invoking the
  monitor.

This avoids silently evaluating a stateful monitor on a broken prefix. Call
`reset_monitors()` only if the monitor's reset semantics really reestablish a
valid state. Otherwise stop or replace the live runtime. A fresh offline replay
can evaluate a complete trace, but that replay runtime deliberately cannot resume
live traffic.

## Arbitration and capability negotiation

The policy first orders responses by:

1. mandatory before optional;
2. higher numeric `priority` first;
3. lexicographically smaller monitor ID as a deterministic tie-break.

`deny_overrides` and `unanimous` reason primarily over mandatory monitors;
`priority` uses the top ordered response. No applicable synchronous monitor
selects `permit_reaction`. In particular, an epsilon observation does not become a
mandatory error or no-verdict response.

The result then passes through two capability checks:

```text
policy candidate
    -> authorized by decisive monitors' allowed_reactions
    -> supported by the decision point's supported_reactions
    -> final adapter reaction
```

`allow` and `log` do not require explicit monitor authorization. Other reactions
do. If a monitor does not authorize the candidate, policy falls back to
`observe_reaction`. If the adapter does not support the candidate, policy tries:

```text
unsupported_fallback, abort, pause, request_approval, escalate,
log, allow, block, compensate, replace
```

and selects the first supported reaction. Adapters must therefore advertise only
what they implement. The built-in interposing boundaries advertise a subset of
`allow`, `log`, `block`, and `replace`.

### Replacement

A replacement is selected only when all of these are true:

- policy selected `replace`;
- `allow_replacement_proposals` is true;
- a decisive response contains a non-null replacement;
- that monitor registration authorizes `replace`;
- a configured replacement validator accepts and returns the safe replacement;
- the adapter boundary supports and understands replacement.

The validator signature is `(event, proposal) -> validated_replacement`. If
validation fails or no valid proposal exists, policy falls back to
`reject_reaction`, which is still authorization- and capability-constrained. If
`reject_reaction` is itself `replace`, policy uses `block` instead so it can never
produce `reaction=replace` without a replacement payload.

## Failure and deadline semantics

For a mandatory monitor, timeout, error, no verdict, and normalized inconclusive
or error are failures. Overall decision deadline expiry also forces failure-policy
selection.

| Failure mode | Selected candidate |
| --- | --- |
| `closed` | `reject_reaction` |
| `open` | `permit_reaction` |
| `observe_only` | `observe_reaction` |

This describes policy intent, not an unconditional physical guarantee. A
fail-closed decision can become a supported fallback such as `log` or `allow` if
the active adapter boundary cannot block and supports no stronger configured
fallback.

Deadlines are monotonic best-effort budgets. They do not terminate arbitrary
synchronous Python code, do not create hard real-time scheduling, and do not
guarantee shutdown of a non-cooperative plugin thread. HTTP request timeout and
retry work is capped by the request's remaining decision budget.

## Post-hoc policy and application handling

Observation responses, asynchronous decision responses, and late synchronous
responses are non-retroactive. The policy maps:

- a returned reject through `posthoc_reject_reaction` (default `escalate`);
- error, timeout, no-verdict, and inconclusive outcomes through
  `posthoc_error_reaction` (default `log`);
- permit to no advisory decision.

The candidate is constrained by the monitor's `allowed_reactions` and the event's
`posthoc_reactions`. A canonical event defaults to `posthoc_reactions: [log]`, so
built-in observation events normally reduce a reject to an audited `log`.

Configure `runtime.advisory_handler: package.module:callable` to receive
`(event, decision)` for selected post-hoc decisions. The handler may be sync or
async. Agentic-RV does not itself implement external paging, pausing,
compensation, or escalation; the handler must do so. A handler action remains
post-hoc and cannot make an already completed operation un-happen.

## Lifecycle and deployment construction

`Deployment` divides configuration work from runtime side effects:

| Action | Effects |
| --- | --- |
| `Deployment.load(path)` | Parse and type-check YAML/JSON/TOML only. |
| `deployment.validate()` | Resolve imports, verify call signatures and environment references, and optionally check SDK modules. Factories are not invoked. |
| `deployment.runtime` | Build monitor instances, policy, advisory handler, and trace writer lazily. |
| `deployment.get_adapter(name)` | Build that enabled built-in or custom adapter lazily. |
| `with deployment` / `async with deployment` | Materialize and start the runtime, then close it on exit. |
| `deployment.adapters` | Materialize every enabled built-in and custom adapter. |

Module import itself may execute user module top-level code, so validation is not a
sandbox. The deployment captures an environment snapshot at construction and
resolves only explicit `$env` values from that snapshot.

Monitor lifecycle order is:

1. build each monitor through its synchronous factory;
2. create one queue/worker per registration;
3. call optional `start()` in configuration order;
4. deliver requests serially;
5. call optional `reset()` when explicitly resetting or before replay;
6. drain queues and call optional `close()` in reverse registration order.

Shutdown is bounded. Failures may be collected into an exception group. A
non-cooperative synchronous daemon thread can outlive the runtime process object,
which is why monitors should honor deadlines and terminate promptly.

## Offline replay

Replay reuses matching, projection, abstraction, monitor invocation, and
normalization, but deliberately bypasses online policy and adapters:

```mermaid
flowchart LR
    T["Recorded canonical events"] --> V["Validate unique IDs<br/>strict sequence"]
    V --> R["Fresh offline Runtime"]
    R --> P["Project + abstract"]
    P --> M["Configured monitors"]
    M --> O["Offline MonitorResponses"]
```

Every replay request has `offline=True`. Decision events retain
`request.decision=True`, but no reaction is selected or applied. A runtime can
replay only once, must be fresh, and becomes offline-only afterward. A monitor
without `reset()` receives no reset action; stateful monitors should implement the
hook or be recreated in a fresh process.

Replay establishes what the currently configured monitors would return for the
recorded observations. It cannot reconstruct unrecorded events or change the
historical system execution.

## Extension points

### New monitor

Use a Python factory or the HTTP protocol. No core or adapter change is required.
Configure subscriptions, projection, abstraction, normalizer, timing, and
reaction authorization per monitor.

### New abstraction or validator

Provide importable callables:

- abstraction: `(projected_mapping) -> JSON-compatible observation`;
- replacement validator: `(canonical_event, proposal) -> validated replacement`;
- advisory handler: `(canonical_event, decision) -> None | awaitable`.

These execute as trusted application code.

### New adapter

Subclass `agentic_rv.adapters.BaseAdapter`. A robust adapter should:

- publish a stable event taxonomy;
- preserve exact pass-through behavior;
- propagate `Scope` and `Correlation`;
- create decisions only before genuinely controllable operations;
- advertise only faithfully implemented reactions;
- validate replacement shapes before changing a call;
- record each attempted intervention;
- emit complete/error/cancelled lifecycle events where the underlying API allows;
- document opaque and observation-only boundaries.

Register an importable class/factory declaratively:

```yaml
adapters:
  custom:
    - id: my-agent
      factory: my_project.adapters:MyAgentAdapter
      kwargs:
        adapter_id: application-agent
        decision_timeout_ms: 500
```

Deployment injects the shared `runtime` keyword and constructs the adapter on first
`get_adapter("my-agent")`. The application must still route calls through the
resulting instance.

The [custom-adapter example](../examples/custom_adapter/) shows the smallest
useful unsupported-framework implementation. See [Adapters](adapters.md) for the
built-in reference behavior.

## Architectural non-guarantees

Agentic-RV does not provide:

- process or capability isolation for Python plugins;
- automatic discovery or patching of SDK clients;
- a complete distributed causal order across multiple runtimes;
- durable queueing or monitor-state persistence;
- cryptographic trace integrity, encryption, rotation, or retention;
- hard termination of arbitrary synchronous monitor code;
- automatic rollback of post-hoc violations;
- formal validation of user specifications, monitors, abstractions, or adapters;
- coverage of operations outside installed adapter boundaries.

These are deployment responsibilities or future extension points, not hidden
assumptions of the current implementation.
