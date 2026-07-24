# LangGraph with a real HTTP monitor boundary

This example runs a **real compiled LangGraph `StateGraph`** while
Agentic-RV sends projected observations to a separate HTTP monitor service. It
demonstrates the deployment shape used when a monitor is implemented in
another process, language, verification tool, or machine.

Everything remains deterministic and local:

- there is no language model or API key;
- the monitor binds only to an ephemeral `127.0.0.1` port;
- `read_records` is allowed and reaches the guarded function;
- `delete_records` is rejected by the HTTP service before that function runs;
- both the deployment runtime and HTTP server are closed after the example.

Plain HTTP is used only for this loopback demonstration. A production monitor
should use authenticated HTTPS.

## Run the example

From the repository root:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[langgraph]"
python -m agentic_rv.cli validate examples/langgraph_http_monitor/deployment.yaml
python -m examples.langgraph_http_monitor.app
```

Using `python -m agentic_rv.cli` keeps the source checkout on Python's import
path. Validation is deliberately side-effect free: it checks the HTTP
configuration and LangGraph dependency but does not contact the endpoint.

The output includes:

```json
{
  "allowed_result": "executed:read_records",
  "blocked_before_effect": true,
  "decision_actions": [
    "read_records",
    "delete_records"
  ],
  "server_stopped": true,
  "side_effects": [
    "read_records"
  ]
}
```

Runtime and request counts are also printed. `side_effects` containing only
`read_records` is the important pre-effect proof.

## What each file does

| File | Responsibility |
| --- | --- |
| [`app.py`](app.py) | Compiles LangGraph, guards the effectful function, starts the local service, and runs allow/block cases. |
| [`server.py`](server.py) | Implements a small but real versioned JSON-over-HTTP monitor endpoint. |
| [`deployment.yaml`](deployment.yaml) | Selects the HTTP client, projection, decision policy, and LangGraph adapter. |
| `README.md` | Explains the integration and the monitor contract. |

The runtime path is:

```text
LangGraph node
    -> Agentic-RV guarded function
       -> projected monitor request
          -> HTTP POST /monitor
             -> correlated permit/reject result
       -> allow: invoke function
       -> block: raise OperationBlocked without invoking it
```

The compiled graph is wrapped as well, so the adapter injects its passive
LangGraph callback handler and creates a graph-level control boundary. This
monitor subscribes only to `langgraph.tool`, keeping the remote service focused
on the effect it controls.

## Follow the rejected request

For `delete_records`:

1. `guard_tool(...)` creates a canonical `langgraph.tool` decision event.
2. The runtime applies the `projection` in `deployment.yaml`. The HTTP service
   receives only the declared identity, scope, tool, and call fields.
3. Agentic-RV serializes a versioned `agentic-rv.monitor-request/v1` envelope
   and sends it with `HTTPMonitor`.
4. The local service returns `agentic-rv.monitor-result/v1`, echoes the
   `monitor_id` and `event_id`, and supplies native verdict `reject`.
5. The strict common normalizer accepts that verdict. The `deny_overrides`
   policy chooses `block`.
6. The LangGraph adapter raises `OperationBlocked` before calling
   `execute_action`.

The service also receives post-operation observations matching its
subscription. Their request envelope has `decision: false`; this example
permits them because they are observations, not held control boundaries.

## The wire protocol a monitor must implement

Agentic-RV sends one JSON object with `content-type: application/json`. A
decision request has this shape (identifiers and timestamps vary):

```json
{
  "schema_version": "agentic-rv.monitor-request/v1",
  "monitor_id": "local-http-policy",
  "event_id": "...",
  "sequence": 3,
  "trace_id": "...",
  "decision": true,
  "offline": false,
  "deadline_at": "...",
  "observation": {
    "kind": "langgraph.tool",
    "payload": {
      "tool": "execute_action",
      "call": {
        "args": [],
        "kwargs": {"action": "delete_records"}
      }
    }
  }
}
```

The endpoint must return a correlated result:

```json
{
  "schema_version": "agentic-rv.monitor-result/v1",
  "monitor_id": "local-http-policy",
  "event_id": "...",
  "verdict": "reject",
  "diagnostics": {"reason": "destructive action"},
  "final": true
}
```

`monitor_id` and `event_id` must exactly match the request. `diagnostics` must
be an object and `final`, when present, must be boolean or null. A response
containing only `schema_version`, `monitor_id`, and `event_id` explicitly means
"no verdict." Unknown fields, redirects, wrong content types, oversized
responses, schema mismatches, and correlation mismatches are rejected.

The native `verdict` need not be `permit` or `reject`. If a monitor returns
formalism-specific values, configure a mapping or threshold normalizer in the
deployment.

## Why the application substitutes the URL

`deployment.yaml` contains a valid development URL so it can be validated on
its own. The example service asks the operating system for an unused ephemeral
port to avoid collisions in tests. `_deployment_for_url(...)` therefore uses
`dataclasses.replace` to change only the parsed `HTTPMonitorSpec.url`; every
other typed deployment setting remains unchanged.

In a real deployment the monitor has a stable URL, so no substitution is
needed:

```python
with Deployment.load("deployment.yaml") as deployment:
    guarded_tool = deployment.langgraph.guard_tool(real_tool)
    graph = deployment.langgraph.wrap_graph(build_graph(guarded_tool))
    result = graph.invoke(input_state)
```

Configure the production endpoint directly in `deployment.yaml`.

## Production checklist

- Use `https://` and leave `allow_insecure_http` false.
- Put credentials in an environment-backed header rather than source control.
- Set `timeout_seconds`, `deadline_ms`, and the adapter decision timeout for
  the latency budget of the controlled action.
- Choose `failure_mode: closed` when an unavailable mandatory monitor must
  stop the action; document any deliberate open-mode behavior.
- Minimize `projection.include` and redact secrets before they cross the
  process boundary.
- Make the service validate request schemas and return correlated identifiers.
- Ensure the monitor service is safe under retries if retries are enabled.
- Never retain and call the original unguarded function from another code path.

## Experiments

- Change the rejected action in `server.py` and rerun the application.
- Change `failure_mode` to `open`, stop the service, and inspect how a monitor
  failure changes the decision. Restore closed mode before running tests.
- Return a custom verdict such as `"unsafe"` and configure a mapping
  normalizer.
- Add or remove projected paths, then inspect `monitor_server.requests` in
  `app.py` to see exactly what crossed the boundary.

Run the focused tests with:

```bash
pytest -q tests/examples/test_langgraph_http_monitor.py
```
