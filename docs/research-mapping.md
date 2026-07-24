# Paper-to-implementation map

This document is a traceability aid for describing Agentic-RV in a paper or
artifact appendix. It maps the framework concepts to concrete implementation
components and states the boundary of each claim. It is not a formal proof of
the Python implementation.

Executable evidence is split deliberately:

- the [`evaluation/`](../evaluation/) harness measures quantitative cost;
- the [evaluation guide](evaluation.md) defines profiles, metrics, artifacts,
  and threats to validity; and
- the
  [LangGraph/Reelay case study](../examples/langgraph_incident_response_reelay/)
  supplies a substantive qualitative witness using an independently developed
  temporal monitor.

## Concept map

| Framework concept | Implementation | Runtime evidence |
| --- | --- | --- |
| Agentic system \(S\) | The application outside this package; concretely the Ollama-controlled LangGraph loop in the capstone | Its model-selected operations are wrapped by an adapter |
| Adapter \(A\) | `agentic_rv.adapters` or a user subclass of `BaseAdapter` | Emits events and applies only advertised reactions |
| Canonical event \(e\) | `CanonicalEvent` (`agentic-rv.event/v1`) | Immutable envelope with source, kind, phase, scope, correlation, payload, and classification |
| Ordered trace prefix \(\sigma\) | Runtime sequence plus JSONL trace | One private runtime loop assigns a unique, increasing sequence |
| Monitor observation function \(\pi_m\) | `FieldProjection` | Include/exclude/redact runs before user abstraction |
| Formalism-specific abstraction \(\alpha_m\) | Registration `abstraction` callable | Receives only the authorized projected view |
| Stateful monitor/oracle \(M_m\) | User Python callable/object or HTTP endpoint | Requests to one monitor instance are serialized |
| Native verdict \(v_m\) | `MonitorResult.verdict` | May be any deterministic JSON value |
| Common verdict \(\hat v_m\) | `permit`, `reject`, `inconclusive`, `error` | An explicit common, mapping, or threshold normalizer |
| Monitor contribution | `MonitorResponse` (`agentic-rv.monitor-response/v1`) | Records native/normalized verdict, status, priority, authorization, latency, and lateness |
| Decision manager \(\Delta\) | `DecisionPolicy` | Deterministic deny-overrides, unanimous, or priority arbitration |
| Backend-neutral reaction \(r\) | `Reaction` | Allow, log, block, pause, request approval, replace, escalate, abort, or compensate |
| Live capability set \(C(e)\) | `DecisionPoint.supported_reactions` | Policy cannot select a reaction the held adapter boundary did not advertise |
| Intervention result | `InterventionOutcome` and `runtime.intervention` event | Adapter records whether translation/application succeeded |
| Offline evaluation | `Runtime.replay` and `agentic-rv replay` | Reuses projections, abstractions, monitors, and normalizers without invoking policy or live adapters |

## Executed pipeline

For a live event, the runtime performs:

1. adapter construction of a versioned event;
2. total-order sequence assignment and optional audit recording;
3. subscription matching for every registered monitor;
4. monitor-specific projection, then redaction, then user abstraction;
5. serialized monitor evaluation;
6. explicit native-verdict normalization;
7. deterministic policy selection for a decision event, or post-hoc advisory
   selection for an observation/late result;
8. adapter-side intervention at an interposing boundary;
9. outcome-event recording.

Observation callbacks use non-blocking submission where the SDK permits it.
Decision events hold the controlled operation until synchronous contributions
are finalized or the absolute decision budget expires.

## Implemented invariants

The implementation enforces the following operational invariants:

- event IDs are unique within one live runtime;
- canonical live sequences are strictly increasing and assigned in one place;
- two registrations cannot share a stateful monitor object;
- a monitor never evaluates two requests concurrently;
- projection precedes user abstraction;
- the default projection excludes payload, metadata, and protocol correlation;
- a synchronous contribution received after finalization cannot change the
  original decision;
- timeout, exception, no-verdict, desynchronization, and deadline expiry enter
  the explicit deployment failure policy;
- a bounded-queue delivery gap marks the affected monitor desynchronized, so a
  stale mandatory oracle cannot silently permit a later decision;
- replay is fresh, exclusive, ordered, offline-only, and does not write orphan
  response records into a live trace;
- replacement proposals are disabled by default and require both monitor
  authorization and adapter capability;
- the policy can select only reactions authorized for decisive monitors and
  supported by the concrete boundary.

These behaviors are exercised by unit, lifecycle, malformed-protocol,
configuration, deterministic adapter, and real-SDK compatibility tests. The CI
matrix covers the advertised Python versions.

## Evaluation witnesses

The evaluation is not one undifferentiated timing number. The checked-in harness
keeps native application work, guarded/no-monitor interposition, monitor
evaluation, projection/redaction, tracing, and allow/block intervention as
separate conditions. Raw worker batches and environment metadata are written
before summaries and plots.

Two profiles have distinct purposes:

- `quick` is a low-budget correctness and reporting smoke test for development
  and CI;
- `paper` uses fresh worker processes and a much larger sampling budget for a
  candidate publication run.

A successful quick run is not evidence that a machine, sample budget, or result
is publication-ready. The complete method and reproducibility checklist are in
[the evaluation guide](evaluation.md).

The external case study instantiates the formal pipeline particularly directly:
the real Ollama model and iterative LangGraph loop form \(S\), schema validation
restricts model output to currently available transitions, YAML projection is
\(\pi_m\), its complete-valuation abstraction is \(\alpha_m\), Reelay's
stateful temporal monitor is \(M_m\), native-verdict mapping is \(\nu_m\),
deployment policy is the decision manager, and
`LangGraphAdapter.guard_tool` supplies the pre-effect intervention boundary.
One preflight verifies the exact Ollama model manifest and a real structured
generation; a subprocess preflight checks the fixed, checksummed Rye property
after the hash-locked Reelay install and before the agent run. Both external
components remain outside every Agentic-RV optional extra, so core test and
dependency claims do not depend on them. When the reviewed Reelay version is
present, the quantitative harness exposes paired `reelay.direct` and
`reelay.agentic_rv` cells over the same fixed monitor and valuation; otherwise
both cells are explicitly unavailable.

## Prevention claim

Agentic-RV can claim prevention only when all of the following hold:

1. the event is classified as a decision event;
2. the adapter owns a boundary before the controlled side effect;
3. the requested reaction is in that boundary's advertised capabilities;
4. the monitor returns before the relevant deadline, or the configured failure
   policy itself selects a preventive fallback;
5. the adapter successfully applies the selected reaction.

Passive callbacks, completed operations, opaque model internals, traffic outside
a wrapped client, and late/asynchronous verdicts do not satisfy this condition.
For those cases the framework provides detection, audit, and configurable
post-hoc routing only. It never reports a post-hoc escalation or compensation
request as retroactive prevention.

## Adapter claim surface

| Adapter | Passive visibility | Interposing boundary |
| --- | --- | --- |
| LangGraph | Callback handler observes graph/node/subgraph, route, model, tool, state/checkpoint, interrupt, stream, cancellation, and error events exposed by callbacks | Graph proxy holds graph calls; `guard_tool` holds native tool calls |
| MCP | Wrapped session observes initialize/capability negotiation, tool calls/results, resource reads/results, protocol errors, and cancellation | Interposing session proxy holds supported requests before dispatch |
| A2A | Wrapped client or official interceptor observes discovery, message/task operations, status/artifact stream items, cancellation, and failures available at that boundary | Interposing client proxy holds supported client requests before dispatch |

Coverage is conditional on using the wrapper/handler/interceptor. The package
does not intercept an SDK client or network path that the application leaves
unwrapped.

## Suggested artifact-evaluation questions

The checked-in evaluation material answers these questions rather than leaving
them as future plug-in points:

- adapter overhead for observations versus held decisions;
- detection and prevention latency under different decision budgets;
- impact of projection/abstraction size on overhead and privacy exposure;
- policy behavior with multiple mandatory/optional monitors;
- fail-open, fail-closed, and observe-only outcomes under timeout/failure;
- record/replay equivalence of monitor input prefixes;
- visibility and prevention coverage at each framework/protocol boundary.

The example denylist monitor is intentionally not evidence for a substantive
safety property; it exists only to test and demonstrate the integration
protocol. The real Ollama/LangGraph/Reelay incident-response case study is the
substantive formal example, while the quantitative harness isolates integration
costs and intervention latency.
