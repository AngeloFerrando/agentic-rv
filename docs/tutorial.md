# Tutorial: monitor an agentic system end to end

This tutorial is the shortest route from a fresh checkout to understanding how
Agentic-RV is meant to be used. LangGraph is the primary application framework,
but the monitor protocol is deliberately independent of LangGraph. The final
chapters show the same boundary with MCP, A2A, HTTP, and an unsupported
framework.

Chapters 1–10 run locally and deterministically without a language model, API
key, public service, or production data. The optional final capstone deliberately
adds a real local Ollama LLM and an external Reelay monitor.

## Choose a route

- **Quick route, about 20 minutes:** setup and chapters 1–3. You will run a real
  monitored LangGraph graph, understand the monitor contract, and control the
  exact data visible to the monitor.
- **Full route, about 60–90 minutes:** complete every chapter. You will also
  explore multiple-monitor policy, failures, asynchronous advice, validated
  replacement, audit/replay, an out-of-process monitor, MCP, A2A, and custom
  adapters.
- **Advanced optional capstone:** after the full route, run a real
  Ollama-controlled LangGraph incident-response agent against a genuine external
  Reelay temporal monitor and reproduce its model-action, formal-verdict, and
  intervention evidence.

Each chapter follows the same pattern: run one command, inspect a small set of
files, change one thing, then state precisely what the example does and does not
guarantee.

## Setup

Run these commands from the repository root:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[all,dev]"
python -m agentic_rv.cli --version
```

On Windows PowerShell, activate with `.venv\Scripts\Activate.ps1`. The remaining
shell snippets use POSIX continuation (`\`) and temporary-path syntax for
compactness. In PowerShell, put a short command on one line or replace `\` with
a backtick, replace `/tmp/...` with a path under `$env:TEMP`, and use
`Get-Content -TotalCount 3` in place of `head -n 3`.

The `all` extra installs LangGraph, MCP, and A2A. For the quick route, installing
`.[langgraph,dev]` is sufficient.

The external capstone is not part of `all`. Its README verifies an exact Ollama
model manifest, installs a hash-pinned third-party monitor in a separate
environment, and runs both model and monitor preflights.

Commands in this tutorial use `python -m agentic_rv.cli`. That form keeps this
source checkout on Python's import path while deployment validation resolves
factories under `examples`. Once your own monitor package is installed, the
shorter `agentic-rv` console command is equivalent.

## The model to keep in mind

```text
agent operation
    -> framework/protocol adapter
    -> canonical event
    -> subscription
    -> per-monitor projection and redaction
    -> optional abstraction
    -> user-supplied monitor
    -> native-verdict normalizer
    -> deterministic policy
    -> adapter-supported reaction
```

Agentic-RV owns the pipeline and the integration protocol. You own:

- the specification and monitor that computes a verdict;
- any abstraction that translates projected events into the monitor's alphabet;
- any trusted replacement validator;
- the placement of wrappers at real application boundaries; and
- the deployment policy appropriate to the system.

The framework does not implement a particular monitoring formalism. A monitor
may be an automaton generated from temporal logic, a rule engine, a statistical
detector, a learned component, or a client for an external verification tool.

Two event classes are fundamental:

- an **observation** records something that already happened and cannot stop it;
- a **decision** is held before a still-controllable operation and may produce a
  supported pre-effect reaction such as `block` or `replace`.

That distinction is more important than the name of any adapter.

## 1. Run the first monitored LangGraph

### Goal

Compile a real LangGraph `StateGraph`, allow one guarded function call, block
another before it executes, and inspect the declarative wiring.

### Run

```bash
python -m agentic_rv.cli validate \
  examples/langgraph_quickstart/deployment.yaml
python -m agentic_rv.cli inspect \
  examples/langgraph_quickstart/deployment.yaml > /tmp/agentic-rv-quickstart.json
python -m examples.langgraph_quickstart.app
```

The important output is:

```text
ALLOW: read_records -> executed:read_records
BLOCK: delete_records -> blocked before execution
SIDE EFFECTS: ["read_records"]
```

`validate` resolves configuration, import targets, signatures, environment
references, and enabled SDK dependencies without starting the monitor.
`inspect` writes the strict, default-expanded deployment to a file. The final
line proves that `delete_records` did not reach the protected function.

### Inspect

Read these files in order:

1. [`examples/langgraph_quickstart/app.py`](../examples/langgraph_quickstart/app.py)
   compiles the graph, guards the function, and wraps the graph.
2. [`examples/langgraph_quickstart/monitor.py`](../examples/langgraph_quickstart/monitor.py)
   is the user-supplied monitor.
3. [`examples/langgraph_quickstart/deployment.yaml`](../examples/langgraph_quickstart/deployment.yaml)
   connects event kinds, projected fields, native verdicts, policy, and adapter.

The application integration is intentionally small:

```python
with Deployment.load("deployment.yaml") as deployment:
    adapter = deployment.langgraph
    guarded_action = adapter.guard_tool(execute_action, name="execute_action")
    graph = build_graph(guarded_action)
    monitored_graph = adapter.wrap_graph(graph)
    result = monitored_graph.invoke({"action": "read_records"})
```

The two wrapped objects serve different purposes:

- `guard_tool` creates a held decision immediately before the function call;
- `wrap_graph` creates graph-operation decision points and injects the passive
  LangGraph callback handler for internal lifecycle visibility.

Calling the original function or original compiled graph from another code path
bypasses the corresponding boundary.

### Experiment

In `deployment.yaml`, replace `delete_records` under `blocked_actions` with
`read_records`, then run the app again. The first invocation is now blocked.
Restore the original value afterward.

### What happened

For the rejected tool call:

1. the adapter created a `langgraph.tool` decision before dispatch;
2. the runtime assigned a total sequence number;
3. subscription and projection selected the monitor and its view;
4. the monitor returned native verdict `reject`;
5. the mapping normalizer produced common verdict `reject`;
6. `deny_overrides` selected `block`;
7. monitor authorization and adapter capability checks kept that reaction; and
8. the adapter recorded the intervention and raised `OperationBlocked`.

### Guarantee and limitation

The example guarantees that this rejected call did not execute through this
guarded callable. It does not prevent code elsewhere from retaining and calling
the original unguarded function, and passive callbacks cannot retroactively
stop work.

Run the focused checks at any time:

```bash
pytest -q tests/examples/test_langgraph_quickstart.py
```

## 2. Replace the example monitor with your specification

### Goal

Understand the only monitor-facing Python protocol required by the framework.

### The minimal contract

A Python monitor is a callable or an object with `evaluate(request)`. Its factory
must be synchronous; evaluation and lifecycle hooks may be synchronous or
asynchronous.

```python
from agentic_rv import MonitorRequest, MonitorResult


class MyMonitor:
    def start(self) -> None:
        # Optional resource initialization.
        pass

    def evaluate(self, request: MonitorRequest) -> MonitorResult:
        unsafe = specification_rejects(request.observation)
        return MonitorResult(
            verdict="violation" if unsafe else "satisfied",
            diagnostics={"state": current_specification_state()},
            final=unsafe,
        )

    def reset(self) -> None:
        # Restore initial prefix state before replay.
        pass

    def close(self) -> None:
        # Optional bounded cleanup.
        pass


def create_monitor() -> MyMonitor:
    return MyMonitor()
```

Register the factory and define the semantics of its native verdicts:

```yaml
implementation:
  type: python
  factory: my_project.monitors:create_monitor
normalizer:
  type: mapping
  mapping:
    satisfied: permit
    violation: reject
```

The monitor receives a `MonitorRequest` with:

- `event_id` and authoritative per-runtime `sequence`;
- the projected/abstracted `observation`;
- `decision`, which says whether a live operation is waiting;
- `offline`, which distinguishes replay;
- an authorized `trace_id`, when projected; and
- `deadline_at` for a held decision budget.

`MonitorResult` carries a native verdict plus optional diagnostics, an untrusted
replacement proposal, and a finality annotation. The framework normalizes and
audits that result; the monitor does not choose adapter-specific control flow
directly.

Returning `None` from `evaluate` means the monitor ran but produced no verdict.
For a mandatory synchronous decision, that is an inconclusive failure—not
permit. Chapter 3 covers the different epsilon mechanism where no request is
created at all.

### Experiment

Change the quickstart monitor's native verdict strings to `safe` and `unsafe`,
then update only the normalizer mapping. Application and adapter code do not
change. Restore the example afterward.

### Guarantee and limitation

Agentic-RV guarantees ordered delivery, explicit normalization, policy
arbitration, and lifecycle mechanics. It does not prove that your specification,
monitor implementation, or native-verdict mapping is semantically correct. Test
the monitor independently and through the actual adapter boundary.

The complete contract is in [Monitor authoring](monitor-authoring.md).

## 3. Control exactly what the monitor sees

### Goal

Explore subscription, projection, three redaction strategies, abstraction,
epsilon/no-symbol behavior, native normalization, prefix state, and monitor
lifecycle on a real graph.

### Run

```bash
python -m agentic_rv.cli validate \
  examples/langgraph_monitor_pipeline/deployment.yaml
python -m examples.langgraph_monitor_pipeline.app
```

The important output is:

```text
BLOCK: export_records before read_records -> blocked before execution
ALLOW: read_records -> executed:read_records
ALLOW: export_records after read_records -> executed:export_records
EPSILON: health_check -> executed:health_check without monitor delivery
MONITOR REQUESTS: 3
LIFECYCLE: {"close": 1, "reset": 1, "start": 1}
SIDE EFFECTS: ["read_records", "export_records", "health_check"]
```

### Inspect

Read:

1. [`deployment.yaml`](../examples/langgraph_monitor_pipeline/deployment.yaml)
   for projection, redaction, abstraction, and normalization;
2. [`monitor.py`](../examples/langgraph_monitor_pipeline/monitor.py) for the
   abstraction and stateful prefix property; and
3. [`app.py`](../examples/langgraph_monitor_pipeline/app.py) for the real graph
   and lifecycle assertions.

The monitor requires `read_records` before `export_records`. Its configured view
applies:

| Original field | Transformation visible to the monitor |
| --- | --- |
| action | retained |
| actor email | deterministic `sha256:...` hash |
| API token | `[MASKED]` |
| internal note | dropped |
| any unlisted field | absent |

Projection is a per-monitor authorization boundary. Payload and metadata fields
are excluded by default, so a monitor that needs tool arguments must explicitly
include paths such as `payload.call.kwargs.action`.

After projection, `to_workflow_symbol` emits a small domain-specific value. It
returns `None` for `health_check` and completion events. That is epsilon: no
`MonitorRequest`, response, timeout, or policy contribution exists for that
monitor/event pair. If every synchronous monitor yields epsilon at a decision,
policy uses the “no synchronous monitor applies” path.

Requests for one monitor registration are serialized. The example monitor can
therefore update ordinary prefix state without concurrent `evaluate` calls from
the same runtime. `start`, `reset`, and `close` expose the lifecycle needed by a
stateful formal monitor.

### Experiment

Try one change at a time:

- change the actor redaction from `hash` to `mask`;
- remove `api_token` from `projection.include` and remove its redaction entry;
- stop returning epsilon for `health_check` and observe four monitor requests;
- change the native values `ok`/`deny` and update only the mapping normalizer.

Restore the files, then run:

```bash
pytest -q tests/examples/test_langgraph_monitor_pipeline.py
```

### Guarantee and limitation

The monitor receives only the transformed view, but the application still uses
its original data. Also, the JSONL audit trace is written before per-monitor
projection. Redacting a monitor view does not sanitize the trace; protect trace
storage separately. Unsalted deterministic hashes provide pseudonymization, not
anonymization.

## 4. Combine monitors, deadlines, failures, and advice

### Goal

See how multiple monitor contributions become one deterministic decision, and
why asynchronous or late results cannot retroactively block an operation.

### Run

```bash
python -m agentic_rv.cli validate \
  examples/langgraph_policy_and_failures/deployment.yaml
python -m agentic_rv.cli validate \
  examples/langgraph_policy_and_failures/fail_closed.yaml
python -m agentic_rv.cli validate \
  examples/langgraph_policy_and_failures/fail_open.yaml
python -m examples.langgraph_policy_and_failures.app
```

The important outcomes are:

| Scenario | Online reaction | Operation | Key evidence |
| --- | --- | --- | --- |
| priority | `allow` | executed | mandatory permit ranks first despite later rejects |
| fail closed | `block` | withheld | mandatory monitor has `status=error`; side-effect list is empty |
| fail open | `allow` | executed | same error is audited; side-effect list contains `publish_report` |

Every scenario excludes `async-auditor` from the online response set and later
records exactly one `log` advisory. The
[example README](../examples/langgraph_policy_and_failures/) explains the full
JSON output.

### The participation controls

These monitor fields are independent:

```yaml
mode: synchronous
mandatory: true
priority: 100
deadline_ms: 200
allowed_reactions: [allow, block, log]
queue_size: 0
```

- A synchronous monitor contributes while a decision is held.
- An asynchronous monitor never delays the operation; its eventual result is
  post-hoc advice.
- A mandatory reject or failure participates according to the selected strategy
  and failure mode.
- An optional reject uses `optional_reject_reaction`.
- Priority controls deterministic ranking; under the `priority` strategy the
  order is mandatory first, then higher numeric priority, then monitor ID.
- `allowed_reactions` limits the authority policy may derive from that monitor.
- A per-monitor deadline includes queue wait and evaluation.

Built-in strategies are:

| Strategy | Rule |
| --- | --- |
| `deny_overrides` | A mandatory rejection wins; otherwise mandatory failures use failure policy. |
| `unanimous` | Every applicable mandatory monitor must permit. |
| `priority` | The highest-ranked applicable response decides. |

Mandatory timeout, error, no-verdict, or normalized inconclusive/error uses:

| Failure mode | Candidate |
| --- | --- |
| `closed` | `reject_reaction` |
| `open` | `permit_reaction` |
| `observe_only` | `observe_reaction` |

The candidate is then checked against every decisive monitor's authorization and
the adapter boundary's supported reactions. “Fail closed” expresses policy
intent; a boundary that cannot block cannot provide a physical blocking
guarantee.

Overall adapter deadlines include startup, sequencing, projection, abstraction,
queueing, monitor evaluation, normalization, arbitration, and replacement
validation. A timed-out synchronous function may finish later because Python
cannot safely terminate arbitrary code. Its late result is audited and handled
only as post-hoc advice, while serial order for a stateful monitor is preserved.

An optional `runtime.advisory_handler` receives `(event, decision)` for selected
post-hoc outcomes. It is application code: Agentic-RV does not know how your
system escalates, pages an operator, or compensates.

### Experiment

Change `failure_mode` in `fail_closed.yaml` from `closed` to `open`, then rerun
the app. Observe that the policy candidate changes while the asynchronous
monitor still cannot retroactively affect an already completed tool call.
Restore the file afterward.

### Guarantee and limitation

Arbitration is deterministic for a fixed ordered set of responses. Deadlines are
best-effort bounds, not hard real-time guarantees. A positive `queue_size` also
introduces an explicit overflow/desynchronization state; use the unbounded
default until the deployment has a tested recovery strategy. See
[Architecture](architecture.md#arbitration-and-capability-negotiation) and
[Configuration](configuration.md) for all edge semantics.

## 5. Apply a validated replacement

### Goal

Allow a monitor to propose safer arguments without treating monitor output as
trusted executable authority.

### Run

```bash
python -m agentic_rv.cli validate \
  examples/langgraph_replacement/deployment.yaml
python -m examples.langgraph_replacement.app
```

Expected output:

```text
ALLOW: sent:40:to:alice
REPLACE: requested 250, executed sent:100:to:bob
EXECUTED CALLS: [{"amount": 40, "recipient": "alice"}, {"amount": 100, "recipient": "bob"}]
```

### Inspect

Read [`monitor.py`](../examples/langgraph_replacement/monitor.py). One class is
the untrusted monitor-side proposer. The separate
`validate_transfer_replacement(event, proposal)` function is trusted
application code. It:

- requires an exact replacement shape;
- preserves the original recipient;
- rejects booleans and non-integer amounts;
- enforces an application-owned hard maximum; and
- constructs a fresh dictionary for the adapter.

Replacement requires every gate:

1. policy selects `replace`;
2. replacement proposals are enabled;
3. a decisive response supplies a proposal and authorizes `replace`;
4. the trusted validator accepts it; and
5. the adapter boundary supports and understands the returned shape.

### Experiment

Modify the monitor to propose a different recipient. Validation fails and the
guarded function is not invoked with redirected arguments. Restore the file and
run:

```bash
pytest -q tests/examples/test_langgraph_replacement.py
```

### Guarantee and limitation

A monitor proposal is data, not authority. If proposal validation fails or no
proposal exists, Agentic-RV never returns `reaction=replace` without a payload.
When `reject_reaction` itself is `replace`, the concrete fallback is `block`,
then normal monitor authorization and adapter capability checks apply. The
validator remains privileged code and must validate semantic constraints, not
just JSON shape.

## 6. Record a trace and replay monitors offline

### Goal

Record the live canonical audit stream, inspect it, and replay its events into a
fresh stateful monitor without rerunning LangGraph or side effects.

### Run

```bash
python -m agentic_rv.cli validate \
  examples/langgraph_trace_replay/deployment.yaml
python -m examples.langgraph_trace_replay.app \
  --output-dir /tmp/agentic-rv-tutorial-traces
```

The JSON output prints a unique `trace_path`. Copy that path in place of
`TRACE.jsonl`:

```bash
head -n 3 TRACE.jsonl
python -m agentic_rv.cli replay \
  examples/langgraph_trace_replay/deployment.yaml \
  TRACE.jsonl \
  --summary-only
```

### Inspect

Read:

- [`app.py`](../examples/langgraph_trace_replay/app.py) for exclusive trace
  creation and programmatic replay;
- [`monitor.py`](../examples/langgraph_trace_replay/monitor.py) for replay-aware
  diagnostics and reset state; and
- [Events and traces](events-and-traces.md) for record schemas.

The JSONL stream contains:

- raw canonical `event` records;
- normalized/native `monitor_response` records; and
- live `decision` records.

Replay reads only canonical events, requires strictly increasing sequences and
unique event IDs, constructs a fresh runtime, calls monitor `reset()` by default,
and marks requests `offline=True`.

### Experiment

Change the monitor or its normalizer, then replay the same trace. This evaluates
a new specification over the same recorded canonical prefix without modifying
historical execution.

### Guarantee and limitation

Replay does not invoke adapters, graphs, tools, policy, or application side
effects. It cannot change the historical run and is not a full simulator. Trace
files contain raw pre-projection events and may contain secrets; Agentic-RV does
not encrypt, rotate, sign, or redact them automatically.

## 7. Move the monitor out of process

### Goal

Keep the LangGraph application boundary while replacing the local Python monitor
with Agentic-RV's real HTTP monitor client and a separate service.

### Run

```bash
python -m agentic_rv.cli validate \
  examples/langgraph_http_monitor/deployment.yaml
python -m examples.langgraph_http_monitor.app
```

The result includes:

```json
{
  "allowed_result": "executed:read_records",
  "blocked_before_effect": true,
  "decision_actions": ["read_records", "delete_records"],
  "server_stopped": true,
  "side_effects": ["read_records"]
}
```

### Inspect

Read [`server.py`](../examples/langgraph_http_monitor/server.py) and
[`deployment.yaml`](../examples/langgraph_http_monitor/deployment.yaml). The
runtime sends `agentic-rv.monitor-request/v1`; the service returns the distinct
native `agentic-rv.monitor-result/v1` and must echo `monitor_id` and `event_id`.
Agentic-RV then creates the normalized/audited
`agentic-rv.monitor-response/v1`.

The example binds a real loopback HTTP server to an ephemeral port and proves
clean shutdown. Validation does not contact the configured endpoint.

### Experiment

Return native value `unsafe` from the service and replace the `common`
normalizer with a mapping. Application code remains unchanged.

### Guarantee and limitation

The same held decision semantics apply, but network/service latency consumes the
decision budget. Production deployments should use authenticated HTTPS, bounded
responses, deliberate retry semantics, least-privilege projection, and a tested
failure mode. Clear HTTP in the example is permitted only for local development.

## 8. Use real MCP and A2A clients

### MCP

Run:

```bash
python -m agentic_rv.cli validate examples/mcp_in_process/deployment.yaml
python -m examples.mcp_in_process.app
```

The example uses the official MCP `Server`, `ClientSession`, protocol types, and
SDK in-memory transport. It permits `echo` and blocks `delete_records` before
the request reaches the server handler. Inspect
[`examples/mcp_in_process/`](../examples/mcp_in_process/).

The production pattern is:

```python
async with Deployment.load("deployment.yaml") as deployment:
    monitored_session = deployment.mcp.wrap_session(real_session)
    await monitored_session.initialize()
    result = await monitored_session.call_tool("search", {"query": "RV"})
```

Wrap the exact `ClientSession` the application uses. Direct calls on the
original session bypass the boundary.

### A2A

Run:

```bash
python -m agentic_rv.cli validate examples/a2a_jsonrpc/deployment.yaml
python -m examples.a2a_jsonrpc.app
```

The example uses the official A2A `ClientFactory`, protobuf request/response
types, JSON-RPC transport, and streaming `send_message` client shape. A
deterministic `httpx.MockTransport` replaces only the remote HTTP peer. The
blocked message never reaches transport. Inspect
[`examples/a2a_jsonrpc/`](../examples/a2a_jsonrpc/).

For a real remote agent, use its `AgentCard` and a normal `httpx.AsyncClient`,
then wrap the official client:

```python
monitored_client = deployment.a2a.wrap(client)
responses = [
    response
    async for response in monitored_client.send_message(request)
]
```

### What remains agnostic

The MCP and A2A monitors read projected canonical observations and do not import
their SDKs. A specification written over a stable cross-framework event taxonomy
can be reused; only the system-facing adapter and event projection need to match
the actual boundary.

The adapters cannot observe remote agent internals, server-side behavior, or SDK
operations outside their documented method coverage. See [Adapters](adapters.md)
before making coverage claims.

## 9. Integrate an unsupported framework

### Goal

Understand the extension point when the application is neither LangGraph, MCP,
nor A2A.

### Run

```bash
python -m agentic_rv.cli validate examples/custom_adapter/deployment.yaml
python -m examples.custom_adapter.app
```

The result shows `read_database` dispatched and `delete_database` withheld. Read:

1. [`adapter.py`](../examples/custom_adapter/adapter.py) for canonical event
   construction and reaction application;
2. [`monitor.py`](../examples/custom_adapter/monitor.py) for the unchanged
   framework-independent monitor protocol;
3. [`deployment.yaml`](../examples/custom_adapter/deployment.yaml) for custom
   adapter construction; and
4. [`app.py`](../examples/custom_adapter/app.py) for lazy retrieval by ID.

A custom adapter must:

1. subclass `BaseAdapter`;
2. emit or publish passive observations;
3. call `request_decision` immediately before a controllable operation;
4. advertise only reactions that exact boundary can enforce;
5. apply the selected reaction faithfully;
6. record the intervention result; and
7. preserve arguments, return values, exceptions, cancellation, streaming, and
   causal correlation on transparent paths.

Register its import target under `adapters.custom`. Deployment injects the shared
runtime into the constructor.

### Guarantee and limitation

The framework trusts an adapter's claims about timing and reaction support. A
custom adapter that emits a “decision” after dispatch or reports `block` without
actually withholding work invalidates the prevention claim. Treat adapter
conformance tests as part of the trusted computing base.

## 10. Move from the tutorial into your project

For a typical LangGraph system:

1. **Package the monitor.** Expose a synchronous factory returning a callable or
   `evaluate` object. Implement `reset` for prefix-dependent replay.
2. **Choose the boundary.** Guard effectful functions and wrap the exact compiled
   graph instance used by the application.
3. **Declare subscriptions.** Use only canonical event kinds the specification
   understands.
4. **Minimize projection.** Include exact required paths, redact before remote
   delivery, and treat the raw trace as separately sensitive.
5. **Declare native semantics.** Configure common, mapping, or threshold
   normalization for every possible monitor verdict.
6. **Choose participation.** Decide sync/async, mandatory/optional, priorities,
   deadlines, authority, arbitration strategy, and failure mode deliberately.
7. **Validate replacement.** If enabled, treat proposals as untrusted and
   validate identity, types, bounds, and semantic invariants.
8. **Test the physical boundary.** Assert that rejected operations produce no
   downstream side effect and that allow paths preserve arguments, results,
   errors, cancellation, and streams.
9. **Test failure paths.** Cover monitor error, no verdict, timeout, late result,
   unavailable HTTP service, unsupported reaction, and shutdown.
10. **Operate the audit path.** Protect traces, define retention, test replay
    reset, and connect advisory decisions to explicit application behavior.

Validate and inspect before starting the application:

```bash
python -m agentic_rv.cli validate path/to/deployment.yaml
python -m agentic_rv.cli inspect path/to/deployment.yaml
```

Then run the complete example suite:

```bash
pytest -q tests/examples
```

## 11. Optional capstone: use an external formal monitor

### Goal

Run a real local Ollama LLM inside an iterative compiled LangGraph agent against
Reelay `25.0.0`, exercise one safe and three unsafe model-selected paths, and
produce sanitized qualitative evidence suitable for inspection or a paper
artifact.

This chapter uses a separate CPython 3.11 environment on Linux because the
case-study lock contains Reelay's manylinux wheels. It is deliberately outside
Agentic-RV's `all`, `dev`, and `evaluation` extras.

### Install and preflight

Install or upgrade [Ollama](https://docs.ollama.com/quickstart), keep its
unauthenticated API on loopback, and explicitly download the reviewed model:

```bash
ollama serve
```

In a second terminal:

```bash
ollama pull llama3.2:3b
```

Then, from the repository root on x86-64 or AArch64 Linux:

```bash
python3.11 -m venv .venv-reelay
source .venv-reelay/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[langgraph,dev]"
python -m pip install \
  --only-binary=reelay \
  --require-hashes \
  -r examples/langgraph_incident_response_reelay/requirements-reelay-linux-py311.lock
python -m examples.langgraph_incident_response_reelay.ollama_preflight
python -m examples.langgraph_incident_response_reelay.preflight
```

The first preflight verifies Ollama's server version, exact installed model
manifest digest, and a real strict-schema generation. The second runs in its own
process and reports `status: "ok"` only when the fixed Rye specification passes
its checksum and direct Reelay witnesses permit safe remediation while
rejecting stale approval and secret-bearing reporting. Do not replace the
Reelay subprocess with an in-process import.

Reelay `25.0.0` may terminate the interpreter for malformed Rye instead of
raising a Python exception. For that reason, this case study accepts only the
reviewed, checksummed [`incident_response.rye`](../examples/langgraph_incident_response_reelay/incident_response.rye).
Never pass agent-generated, remotely supplied, or otherwise unreviewed Rye text
to the native constructor.

### Run

```bash
python -m agentic_rv.cli validate \
  examples/langgraph_incident_response_reelay/deployment.yaml
python -m examples.langgraph_incident_response_reelay.app \
  --evidence-dir build/incident-response-evidence
pytest -q \
  tests/examples/test_incident_response_ollama.py \
  tests/examples/test_langgraph_incident_response_reelay.py
```

On every LangGraph turn, the real model chooses one validated action from the
state-dependent schema. The safe path completes. Unsafe paths are stopped at
the destructive remediation boundary when approval is missing or stale, and at
the external report boundary when the report contains a secret. The evidence
directory contains matching JSON and Markdown records with model identity,
selected actions, timing/token counters, and formal history; every rejected
action is absent from its scenario's side-effect list.

If a real model chooses a different valid ordering, `target_witness=false`
records the drift. Formal rejection still has to occur before any blocked
effect. The framework never silently substitutes the scripted test double.

General Agentic-RV tracing is disabled in this case because raw trace records
are written before per-monitor projection and could contain the credential or
report. The app exports a purpose-built sanitized formal history instead. It
does not run `Runtime.replay`; add replay only after designing and reviewing a
trace projection appropriate for the protected data.

### Inspect

Read these files in order:

1. [`incident_response.rye`](../examples/langgraph_incident_response_reelay/incident_response.rye)
   for the formal property;
2. [`monitor.py`](../examples/langgraph_incident_response_reelay/monitor.py) for
   complete valuations, native Reelay invocation, and reconstruction-based
   reset;
3. [`app.py`](../examples/langgraph_incident_response_reelay/app.py) for the
   iterative agent graph, scenarios, pre-effect side-effect assertions, and
   evidence writer;
4. [`llm.py`](../examples/langgraph_incident_response_reelay/llm.py) and
   [`ollama-lock.json`](../examples/langgraph_incident_response_reelay/ollama-lock.json)
   for the provider-neutral model protocol, native Ollama client, structured
   action schema, manifest verification, and sanitized usage evidence;
5. [`deployment.yaml`](../examples/langgraph_incident_response_reelay/deployment.yaml)
   for least-privilege projection, abstraction, verdict normalization, and
   blocking authority;
6. [`preflight.py`](../examples/langgraph_incident_response_reelay/preflight.py)
   for the direct allow/reject witnesses executed outside the agent process;
7. [`reelay-lock.json`](../examples/langgraph_incident_response_reelay/reelay-lock.json)
   and the requirements lock for external version, commit, platform, and wheel
   hashes.

The monitor receives only Agentic-RV's projected, framework-neutral valuation.
It never imports LangGraph or Ollama. Credentials and report bodies never enter
the LLM prompt, and model output cannot set trusted safety propositions. The
same facade and fixed specification are used by every scenario, while each
scenario gets fresh model-client evidence and a fresh native monitor instance.

### Experiment and interpretation

Run one witness in isolation:

```bash
python -m examples.langgraph_incident_response_reelay.app \
  --scenario stale-approval \
  --evidence-dir build/stale-approval-evidence
```

Compare its complete verdict prefix with the safe witness. One formal time step
means one total valuation delivered to Reelay—not wall time, a LangGraph
super-step, an LLM turn, or the global event sequence. Model turns therefore do
not age approval in the formal property; only guarded decision/completion
symbols do. Omitting events through epsilon filtering would change that bounded
temporal distance.

For deterministic enforcement regression without claiming real-LLM evidence:

```bash
python -m examples.langgraph_incident_response_reelay.app --llm scripted
```

For the opt-in live-model pytest:

```bash
AGENTIC_RV_LIVE_OLLAMA=1 \
pytest -q tests/examples/test_incident_response_ollama.py -k live_ollama
```

This capstone demonstrates portability and pre-effect enforcement at the
instrumented tool boundary. It does not generalize one Reelay result to every
monitor formalism or observe unwrapped operations. See the
[evaluation guide](evaluation.md) for the quantitative harness, reporting
profiles, and threats to validity.

## Functionality map

| Capability | Runnable example | Full reference |
| --- | --- | --- |
| Strict deployment validation and inspection | LangGraph quickstart | [Configuration](configuration.md) |
| Canonical events, scope, correlation, held decisions | Quickstart, all adapters | [Events and traces](events-and-traces.md) |
| Python monitor protocol and native verdicts | Quickstart | [Monitor authoring](monitor-authoring.md) |
| Projection, redaction, abstraction, epsilon | Monitor pipeline | [Monitor authoring](monitor-authoring.md#subscriptions-projection-and-abstraction) |
| Stateful order and lifecycle | Monitor pipeline, trace/replay | [Monitor authoring](monitor-authoring.md#stateful-monitors-and-lifecycle) |
| Common, mapping, and threshold normalizers | HTTP, LangGraph examples; threshold in reference | [Configuration](configuration.md#normalizers) |
| Multiple monitors, strategies, deadlines, failures | Policy and failures | [Architecture](architecture.md) |
| Asynchronous/late advisory decisions | Policy and failures | [Architecture](architecture.md) |
| Validated replacement | LangGraph replacement | [Security and guarantees](security-and-guarantees.md#replacement-security) |
| JSONL audit and offline replay | LangGraph trace/replay | [Events and traces](events-and-traces.md) |
| Remote monitor wire protocol | LangGraph HTTP monitor | [Monitor authoring](monitor-authoring.md#http-monitor-protocol) |
| Real LangGraph boundary | All `langgraph_*` examples | [Adapters](adapters.md#langgraph) |
| Real MCP boundary | MCP in process | [Adapters](adapters.md#mcp) |
| Real A2A boundary | A2A JSON-RPC | [Adapters](adapters.md#a2a) |
| Unsupported framework extension | Custom adapter | [Adapters](adapters.md#custom-adapters) |
| Real LLM, external formal monitor, and sanitized qualitative evidence | Ollama/LangGraph/Reelay incident response | [Evaluation](evaluation.md#qualitative-ollamalanggraphreelay-case-study) |
| Quantitative overhead and reproducible reports | `evaluation/` benchmark harness | [Evaluation](evaluation.md#smoke-run-versus-paper-run) |
| Threat model and deployment checklist | Tutorial and example boundary notes | [Security and guarantees](security-and-guarantees.md) |

Advanced operational topics—bounded-queue overflow and desynchronization,
deliberately malformed monitor protocols, distributed ordering, and
resource-exhaustion testing—are covered in the reference documentation and test
suite rather than made part of the beginner path.

At this point you should be able to state the complete integration rule in one
sentence:

> Provide the monitor and its declarative view/semantics, then route the actual
> application operation through an adapter boundary that can enforce the desired
> reaction before the effect occurs.
