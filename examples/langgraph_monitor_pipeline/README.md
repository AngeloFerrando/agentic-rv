# LangGraph monitor-facing data pipeline

This self-contained example goes beyond allow/block wiring. It uses a **real
compiled LangGraph `StateGraph`** to demonstrate how one canonical tool event is
turned into a deliberately limited monitor symbol:

```text
guarded tool call
    -> canonical langgraph.tool event
    -> explicit field projection
    -> hash / mask / drop redaction
    -> domain abstraction (or epsilon)
    -> stateful monitor
    -> native-verdict normalization
    -> policy
    -> LangGraph allow or block
```

Everything runs locally and deterministically. There is no LLM, API key,
network service, database, or destructive operation. The example uses an
in-memory list as the observable side effect.

The monitor implements a tiny prefix property: `export_records` may run only
after `read_records` has occurred. The first export is blocked before the
underlying function runs; a read followed by an export is allowed.

## 1. Install

From the repository root:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[langgraph,dev]"
```

On Windows PowerShell, activate the environment with
`.venv\Scripts\Activate.ps1`.

## 2. Inspect the example

| File | Role |
| --- | --- |
| [`app.py`](app.py) | Compiles the real graph, guards its action function, wraps the graph, and runs the demonstration prefix. |
| [`monitor.py`](monitor.py) | Defines the post-projection abstraction and stateful Python monitor with `start`, `reset`, `evaluate`, and `close`. |
| [`deployment.yaml`](deployment.yaml) | Declares projection, redaction, abstraction, normalization, policy, and the LangGraph adapter. |
| `README.md` | The walkthrough you are reading. |

`build_graph(...)` receives the already guarded function. The application then
invokes the wrapped compiled graph:

```python
guarded_action = adapter.guard_tool(execute_action, name="workflow_action")
compiled_graph = build_graph(guarded_action)
monitored_graph = adapter.wrap_graph(compiled_graph)
```

Both boundaries matter. Calling the original function bypasses tool
interposition; invoking the original compiled graph bypasses graph
interposition and automatic callback injection.

## 3. Validate before running

Run this exact command from the repository root:

```bash
python -m agentic_rv.cli validate \
  examples/langgraph_monitor_pipeline/deployment.yaml
```

The module form is intentional for a source checkout: it keeps the repository
root on Python's import path so the example-local monitor factory can be
resolved. Validation checks configuration, import targets, call signatures,
and the installed LangGraph extra without constructing the monitor.

The JSON report should contain:

```json
{
  "enabled_adapters": ["langgraph"],
  "monitors": ["workflow-prefix"],
  "valid": true
}
```

The actual report also lists the resolved import targets and schema version.

## 4. Run it

Still from the repository root:

```bash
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

The printed `SANITIZED OBSERVATIONS` contain a `sha256:...` actor fingerprint
and the literal credential `[MASKED]`. They do not contain the email, API token,
or internal note. Runtime counters and the precise block reason add more lines.

The four graph invocations create four guarded tool decision points, but the
monitor receives only three requests. `health_check` becomes epsilon in the
abstraction and is deliberately not delivered.

## 5. Understand projection and redaction

The graph passes these keyword arguments to the guarded function:

```text
action
actor_email
api_token
internal_note
```

`deployment.yaml` explicitly authorizes the monitor-facing fields. It then
applies three independent transformations before user abstraction code runs:

| Input field | Strategy | Value visible to the abstraction |
| --- | --- | --- |
| `actor_email` | `hash` | Deterministic `sha256:<hex>` string |
| `api_token` | `mask` | `[MASKED]` |
| `internal_note` | `drop` | Field absent |
| `action` | none | Original action string |

Fields not present in `projection.include` are absent as well. Prefer explicit
inclusion over `allow_all: true`: projection is the authorization boundary for
each monitor.

Redaction is applied **before**
`to_workflow_symbol(view)`. Therefore that abstraction can derive its symbol
from the authorized view but cannot recover a dropped or replaced value through
its argument.

Two security details are important:

- deterministic unsalted hashes are useful for equality and
  pseudonymization, not anonymization; low-entropy values may be guessable;
- projection limits what this monitor receives. It does not rewrite the
  application's original graph state, and a configured audit trace records the
  canonical event separately. Design audit storage and retention accordingly.

## 6. Understand abstraction and epsilon

The configured abstraction emits a compact domain value:

```json
{
  "symbol": "tool:read_records",
  "action": "read_records",
  "actor_fingerprint": "sha256:...",
  "credential": "[MASKED]",
  "internal_note_present": false
}
```

Its import target and descriptive domain are declared in YAML:

```yaml
abstraction: examples.langgraph_monitor_pipeline.monitor:to_workflow_symbol
input_domain: workflow-symbol/v1
```

The abstraction returns `None` for:

- non-decision or non-`before` events, including tool completion observations;
- `health_check`.

This is epsilon/no-symbol behavior: the runtime creates no `MonitorRequest`, no
response, and no policy contribution for that monitor and event. It is
different from `evaluate(request) -> None`, where the monitor was invoked but
returned no verdict.

Because no synchronous monitor applies to the health check, policy follows the
configured `permit_reaction: allow`. Treat such filters as part of the
specification and test them explicitly.

## 7. Understand the stateful monitor lifecycle

`StatefulWorkflowMonitor` implements all optional lifecycle hooks:

```python
def start(self) -> None: ...
def reset(self) -> None: ...
def evaluate(self, request: MonitorRequest) -> MonitorResult: ...
def close(self) -> None: ...
```

The runtime calls `start()` before delivery and `close()` during bounded
shutdown. The example explicitly calls `reset_monitors()` once before its
prefix; replay also resets by default.

Requests to one monitor registration are serialized, so its ordinary prefix
state (`_prerequisite_seen`) is not concurrently mutated by two evaluations
from the same runtime. Separate monitor instances may run concurrently.

The prefix evolves as follows:

| Symbol | State before | Native verdict | State after |
| --- | --- | --- | --- |
| `tool:export_records` | no read | `deny` | no read |
| `tool:read_records` | no read | `ok` | read seen |
| `tool:export_records` | read seen | `ok` | read seen |

The YAML mapping normalizer translates `deny -> reject` and `ok -> permit`.
The formalism-specific monitor therefore does not need to return framework
policy reactions such as `block`.

## 8. Adapt it to your monitor

Keep the integration protocol and replace the demonstration semantics:

1. Implement a synchronous factory that returns a callable object or an object
   with `evaluate(request)`.
2. Subscribe only to canonical event kinds your monitor understands.
3. Explicitly project the minimum required fields.
4. Add redaction and a deterministic abstraction if the monitor consumes a
   domain-specific alphabet.
5. Map native verdicts to `permit`, `reject`, `inconclusive`, or `error`.
6. Implement `reset()` when verdicts depend on an event prefix.
7. Test both accepted and rejected prefixes, every epsilon branch, and the
   assertion that blocked operations never reach the side-effect function.

The monitor may be a generated automaton, temporal-logic checker, policy
engine, statistical detector, or a client for a separately deployed monitor.
Only its declared protocol-facing behavior needs to match the registration.

If the monitored application is not LangGraph, the projection, abstraction,
normalizer, lifecycle, and monitor code remain the same. Replace the adapter
boundary with MCP, A2A, or a custom adapter that emits canonical events and
faithfully enforces its advertised reactions.

## 9. Try controlled experiments

Make one change at a time and rerun the application:

- change `protected_action` to `read_records` to move the blocked point;
- remove the `health_check` epsilon branch and observe four monitor requests;
- change `actor_email: hash` to `actor_email: mask`;
- remove `payload.call.kwargs.api_token` from `include` and then remove its
  now-unnecessary redaction entry;
- change the normalizer mapping to see why native/common verdict separation
  belongs in configuration.

Restore the original files before running tests.

## 10. Run the focused tests

```bash
pytest -q tests/examples/test_langgraph_monitor_pipeline.py
```

The tests validate the deployment, exercise the abstraction's epsilon paths,
compile and invoke the real graph, prove prefix-dependent enforcement before
side effects, verify all lifecycle calls, check all three redaction strategies,
and execute the documented command in a subprocess.
