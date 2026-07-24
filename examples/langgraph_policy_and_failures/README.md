# LangGraph multi-monitor policy, failures, and advisories

This self-contained example puts four monitors around a **real compiled
LangGraph `StateGraph`** and runs the same guarded tool under three deployment
policies:

| Scenario | Strategy / failure mode | Result |
| --- | --- | --- |
| `deployment.yaml` (`priority`) | `priority` / `closed` | The highest-ranked mandatory monitor permits, so the tool runs. |
| `fail_closed.yaml` | `deny_overrides` / `closed` | A mandatory monitor raises an error, so the tool is blocked. |
| `fail_open.yaml` | `deny_overrides` / `open` | The same mandatory error is audited, but the tool runs. |

The example is local and deterministic. It uses no LLM, API key, network
service, or database. The guarded operation only appends
`"publish_report"` to an in-memory list.

It demonstrates:

- more than one monitor observing the same decision point;
- synchronous online participants versus an asynchronous advisory monitor;
- mandatory versus optional contributions;
- deterministic ordering by mandatory status, priority, and monitor ID;
- a deliberate monitor exception under fail-closed and fail-open policy;
- a configured post-hoc advisory handler;
- the distinction between a monitor's participation `mode` and whether its
  Python implementation uses `def` or `async def`.

## 1. Install

From the repository root:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[langgraph,dev]"
```

On Windows PowerShell, activate with `.venv\Scripts\Activate.ps1`.

## 2. Inspect the files

| File | Role |
| --- | --- |
| [`app.py`](app.py) | Compiles the graph, guards the tool, runs all scenarios, and exposes decisions through an in-memory audit sink. |
| [`monitor.py`](monitor.py) | Provides deterministic permit, reject, failure, and delayed monitor stubs plus the advisory handler. |
| [`deployment.yaml`](deployment.yaml) | The primary scenario: mandatory-first priority arbitration and deterministic tie-breaking. |
| [`fail_closed.yaml`](fail_closed.yaml) | Treats the deliberate mandatory monitor exception as a block. |
| [`fail_open.yaml`](fail_open.yaml) | Treats the same exception as permission to continue. |
| `README.md` | The walkthrough you are reading. |

The application code is unchanged across scenarios. Only the monitor
specification and runtime policy change.

## 3. Validate before running

Run these commands from the repository root:

```bash
python -m agentic_rv.cli validate \
  examples/langgraph_policy_and_failures/deployment.yaml
python -m agentic_rv.cli validate \
  examples/langgraph_policy_and_failures/fail_closed.yaml
python -m agentic_rv.cli validate \
  examples/langgraph_policy_and_failures/fail_open.yaml
```

The module form keeps the source checkout on Python's import path, allowing the
example-local monitor and advisory targets to resolve. Each JSON report should
contain:

```json
{
  "enabled_adapters": ["langgraph"],
  "monitors": [
    "alpha-mandatory",
    "zeta-mandatory",
    "optional-review",
    "async-auditor"
  ],
  "valid": true
}
```

Validation resolves imports and checks signatures and optional SDK
dependencies. It does not construct or invoke the monitor objects.

## 4. Run all three scenarios

```bash
python -m examples.langgraph_policy_and_failures.app
```

The command prints a JSON object. Random event IDs differ, but the important
fields are deterministic:

```text
priority:
  outcome: executed
  online_reaction: allow
  online_response_order:
    [alpha-mandatory, zeta-mandatory, optional-review]
  async_monitor_in_online_decision: false

fail_closed:
  outcome: blocked
  online_reaction: block
  online_statuses.zeta-mandatory: error
  side_effects: []

fail_open:
  outcome: executed
  online_reaction: allow
  online_statuses.zeta-mandatory: error
  side_effects: [publish_report]
```

Every scenario also contains one advisory from `async-auditor`. The application
calls `flush_sync()` before reading the output, so queued post-hoc work has
finished.

## 5. Follow the real LangGraph control boundary

`app.py` compiles a one-node graph and injects an already guarded function:

```python
guarded_action = adapter.guard_tool(execute_action, name="publish_report")
graph = adapter.wrap_graph(build_graph(guarded_action))
graph.invoke({"action": "publish_report"}, ...)
```

`wrap_graph` interposes on graph execution and injects the passive LangGraph
callback handler. `guard_tool` creates the relevant `langgraph.tool` decision
point before the in-memory side effect.

All four monitors subscribe only to `langgraph.tool`. The configured
`decision_events_only` abstraction returns `None` for completion observations,
so the monitors receive the controllable `before` event exactly once.

Calling `execute_action` directly would bypass this tool guard. Application
developers must place guards at every side-effect boundary that is meant to be
preventable.

## 6. Understand online participation

The monitor registrations are:

| Monitor | Mode | Mandatory | Priority | Behavior |
| --- | --- | ---: | ---: | --- |
| `alpha-mandatory` | synchronous | yes | 100 | Permit |
| `zeta-mandatory` | synchronous | yes | 100 | Reject in `deployment.yaml`; raise in the failure scenarios |
| `optional-review` | synchronous | no | 1000 | Reject |
| `async-auditor` | asynchronous | yes | 10000 | Delayed reject |

Only registrations with `mode: synchronous` participate in the online policy
decision. Therefore the apparently highest-priority `async-auditor` is absent
from `online_response_order`.

`mandatory: true` does not turn an asynchronous registration into an online
participant. Its result is still post-hoc. Conversely, a synchronous
registration may be implemented by either ordinary `def evaluate(...)` or
`async def evaluate(...)`; the runtime can invoke both. The deployment `mode`
describes control-flow participation, not Python syntax.

## 7. Understand deterministic ordering and priority

Before arbitration, responses are sorted by:

1. mandatory before optional;
2. higher numeric priority before lower priority;
3. lexicographically smaller monitor ID as the final tie-breaker.

That produces:

```text
alpha-mandatory, zeta-mandatory, optional-review
```

`alpha-mandatory` and `zeta-mandatory` tie on mandatory status and priority, so
their IDs decide the order. Although `optional-review` has priority 1000, it
comes after both mandatory monitors.

Under the primary configuration's `priority` strategy, only the first ordered response is decisive.
Thus `alpha-mandatory` permits and the tool executes even though the other two
synchronous monitors reject. This behavior is deliberate, not a race: monitor
completion scheduling does not change the policy order.

Use `priority` only when this ranking faithfully represents the intended
authority model. If any mandatory rejection should dominate, use
`deny_overrides`.

## 8. Understand mandatory, optional, and fail-open/closed

The two failure deployments use `deny_overrides`. `zeta-mandatory` deliberately
raises:

```python
raise RuntimeError("deliberate monitor failure")
```

The runtime converts this exception into an auditable response with
`status: error` and `verdict: error`; the monitor exception does not escape into
LangGraph.

With `failure_mode: closed`, a mandatory error selects the configured
`reject_reaction: block`. The guarded function is never called, which is why
`side_effects` is empty.

With `failure_mode: open`, the same mandatory error selects
`permit_reaction: allow`. The error remains visible in the response and runtime
counters, but `publish_report` reaches the in-memory side effect.

The optional monitor's rejection is reported, but it is not treated like a
mandatory veto. When an optional rejection is the decisive condition under
`deny_overrides`, `optional_reject_reaction` controls the result; these files
set it to `log`.

Failure mode is a safety/availability choice:

- fail-closed protects the guarded operation when a mandatory monitor cannot
  answer, at the cost of availability;
- fail-open preserves availability, at the cost of executing without the
  missing assurance;
- `observe_only` is the third supported mode and selects `observe_reaction`.

Choose this per deployment threat model; do not treat fail-open as a harmless
performance setting.

## 9. Understand asynchronous advisory results

`async-auditor` is intentionally configured with:

```yaml
mode: asynchronous
mandatory: true
priority: 10000
```

Its delayed rejection is delivered to the same runtime, normalized, audited,
and mapped by `posthoc_reject_reaction`. The configured
`handle_advisory(event, decision)` receives a `log` decision and records it for
display.

The online decision does **not** wait for this monitor. A post-hoc result cannot
retroactively block, replace, or undo a tool call. The handler may log,
escalate through an external channel, or start an explicitly designed
compensation workflow, but only if the event and adapter advertise that
post-hoc reaction and the monitor is authorized to request it.

In this LangGraph example the event advertises `log` post-hoc capability, so
the policy uses `log`. The online guard separately advertises allow, log, block,
and replace at the still-controllable boundary.

The output's `response_late: false` is not a contradiction. `late` records
whether an invocation finished after a configured deadline. An intentionally
asynchronous registration is post-hoc regardless of that flag.

## 10. Why the application installs an in-memory audit sink

The deployment files disable persistent tracing to keep repeated runs clean.
`app.py` replaces the runtime's no-op writer with `MemoryAuditWriter` before
startup solely so the tutorial can print full policy decisions:

```python
audit = MemoryAuditWriter()
deployment = Deployment.load(config_path)
deployment.runtime.audit_writer = audit
```

For research runs and production deployments, prefer the configured JSONL
trace so events, monitor responses, decisions, and interventions survive the
process. The trace/replay example demonstrates that workflow.

## 11. Adapt the example

Replace the stubs while keeping the protocol:

1. Point each `implementation.factory` at a synchronous factory that returns a
   callable or an object with `evaluate(request)`.
2. Project only fields each monitor is authorized and able to consume.
3. Normalize each monitor's native result into `permit`, `reject`,
   `inconclusive`, or `error`.
4. Mark only monitors that must hold the operation as `synchronous`.
5. Set `mandatory`, `priority`, and the policy strategy as an explicit
   authority model.
6. Give every synchronous monitor a realistic `deadline_ms`, below the
   adapter's total `decision_timeout_ms`.
7. Implement an advisory handler only for concrete post-hoc actions your
   system can safely perform.
8. Test that blocked operations never reach their real side effects and that
   asynchronous advice is never mistaken for prevention.

If the monitored system is not LangGraph, the monitor registrations, policy,
failure modes, and advisory semantics remain the same. Replace the boundary
with the MCP, A2A, or custom adapter and advertise only reactions that boundary
can faithfully enforce.

## 12. Controlled experiments

Try one change at a time:

- Change `alpha-mandatory` to priority 99 in `deployment.yaml`; the rejecting
  `zeta-mandatory` becomes first and blocks.
- Rename `alpha-mandatory` to `omega-mandatory`; the equal-priority tie-break
  changes deterministically.
- Change `optional-review` to `mandatory: true`; its numeric priority 1000 now
  ranks first among online responses.
- Change `fail_open.yaml` to `failure_mode: observe_only` and inspect the
  selected `observe_reaction`.
- Change `async-auditor` to `mode: synchronous`; its delay enters the online
  decision budget and its priority and verdict become enforceable.

Restore the files before running the test suite.

## 13. Run focused tests

```bash
pytest -q tests/examples/test_langgraph_policy_and_failures.py
```

The tests validate every deployment, exercise the monitor protocol, run the
real compiled graph, assert the side-effect boundary, verify response order,
and execute the documented module command in a subprocess.
