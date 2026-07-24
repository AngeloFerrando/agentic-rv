# Example 01 — LangGraph allow/block quickstart

This is the smallest end-to-end example that uses a **real compiled
LangGraph `StateGraph`** and a synchronous Agentic-RV monitor. It runs entirely
locally: there is no language model, API key, network service, or destructive
operation.

The graph accepts an action and calls one guarded Python function:

- `read_records` is permitted and the function runs;
- `delete_records` is rejected before the function runs.

The example deliberately models the function's side effect with an in-memory
list. At the end, that list contains only `read_records`, which makes the
pre-effect guarantee easy to inspect.

## 1. Install

From the repository root:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[langgraph]"
```

On Windows PowerShell, activate the environment with
`.venv\Scripts\Activate.ps1`.

## 2. Inspect the four pieces

This folder is self-contained:

| File | Role |
| --- | --- |
| [`app.py`](app.py) | Builds a real `StateGraph`, guards the tool, wraps the compiled graph, and runs two inputs. |
| [`monitor.py`](monitor.py) | User-provided monitor implementing the Agentic-RV monitor protocol. |
| [`deployment.yaml`](deployment.yaml) | Connects the monitor, policy, projection, and LangGraph adapter. |
| `README.md` | The walkthrough you are reading. |

The integration has two interposing boundaries:

```text
application -> wrapped compiled graph -> graph decision
                                      -> graph node
                                      -> guarded function -> tool decision
```

The graph wrapper injects Agentic-RV's passive callback handler as well. That
produces node and graph lifecycle observations, but the safety decision in this
example is made at the guarded function boundary.

## 3. Validate the deployment

Run validation from the repository root:

```bash
python -m agentic_rv.cli validate examples/langgraph_quickstart/deployment.yaml
```

Validation checks the configuration, monitor factory, adapter constructor, and
installed optional dependencies without constructing the monitor.

## 4. Run it

Still at the repository root:

```bash
python -m examples.langgraph_quickstart.app
```

The important lines are:

```text
ALLOW: read_records -> executed:read_records
BLOCK: delete_records -> blocked before execution
SIDE EFFECTS: ["read_records"]
```

The exception message and runtime counters may contain additional detail.

## 5. Follow one event through the pipeline

For `delete_records`:

1. `adapter.guard_tool(...)` creates a `langgraph.tool` **decision event** before
   calling the underlying function.
2. The runtime applies the monitor's configured projection. The monitor sees
   the event identity, kind, phase, and `payload.call`; it does not receive every
   canonical event field.
3. `ActionPolicyMonitor.evaluate(...)` reads the requested action and returns
   its native verdict, `reject`.
4. The mapping normalizer converts `reject` to Agentic-RV's common `reject`
   verdict.
5. The `deny_overrides` policy selects the configured `block` reaction.
6. The LangGraph adapter records the intervention and raises
   `OperationBlocked`. The wrapped function has not been invoked.

For `read_records`, the same pipeline produces `permit` and then `allow`, so the
function executes exactly once.

## 6. Change the specification

Open `deployment.yaml` and change:

```yaml
blocked_actions:
  - delete_records
```

For example, replace it with `read_records`, then run
`python -m examples.langgraph_quickstart.app` again. The first invocation will
now be blocked. Restore the original value before running the example's tests.

The monitor returns strings because this example pretends that `permit` and
`reject` are the native verdicts of an external verification formalism. The
`normalizer` section is where those native values are mapped to the common
Agentic-RV verdict domain. A real monitor can instead connect to any formalism,
provided it follows the same request/result protocol.

## 7. Adapt the pattern to a real LangGraph application

Keep the integration order used in `app.py`:

```python
with Deployment.load("deployment.yaml") as deployment:
    adapter = deployment.langgraph
    guarded_tool = adapter.guard_tool(real_tool, name="real_tool")
    compiled_graph = build_your_graph(guarded_tool)
    monitored_graph = adapter.wrap_graph(compiled_graph)
    result = monitored_graph.invoke(input_state)
```

Two details matter:

- put the **guarded** callable into the graph, not the original callable;
- invoke the **wrapped** compiled graph, not the original compiled graph.

Code paths that retain and call either original object bypass that interposition
boundary.

If your application is not built with LangGraph, keep `monitor.py` and the
policy concepts, then use the MCP, A2A, or custom adapter boundary appropriate
to the application. Monitors consume canonical projected observations, so they
do not need to be rewritten merely because the agent framework changes.

## 8. Run the focused tests

From the repository root:

```bash
pytest -q tests/examples/test_langgraph_quickstart.py
```

The tests compile and invoke the real graph, prove that the denied function
call did not occur, validate the configuration, and execute the documented
command in a subprocess.
