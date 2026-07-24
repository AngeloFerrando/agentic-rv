# Custom adapter — framework-agnostic extension

This example shows the integration boundary for an agent framework that
Agentic-RV does not support out of the box. It has no LangGraph, MCP, or A2A
dependency. The hypothetical framework exposes one operation,
`execute(action)`, and the custom adapter holds that operation until the
configured monitor returns.

## Run it

From the repository root:

```bash
python -m pip install -e .
python -m agentic_rv.cli validate examples/custom_adapter/deployment.yaml
python -m examples.custom_adapter.app
```

Using `python -m agentic_rv.cli` keeps this source checkout on Python's import
path while validation resolves the example-local factories.

The result includes:

```json
{
  "delete_database_dispatched": false,
  "enabled_adapters": [
    "demo"
  ],
  "read_database_dispatched": true
}
```

Only `demo` is enabled. This example deliberately does not install or construct
any built-in SDK adapter.

## Files and control flow

| File | Role |
| --- | --- |
| [`adapter.py`](adapter.py) | Converts the hypothetical framework operation into a canonical decision event and enforces the selected reaction. |
| [`monitor.py`](monitor.py) | Implements the user-monitor protocol and returns native `permit` or `reject` verdicts. |
| [`deployment.yaml`](deployment.yaml) | Registers both factories and maps native verdicts to common Agentic-RV verdicts. |
| [`app.py`](app.py) | Loads the deployment and exercises the allow and block paths. |

For each call, `DemoAdapter.execute`:

1. creates a `demo.action` decision event before dispatch;
2. declares that this boundary can enforce `allow`, `log`, and `block`;
3. waits for runtime arbitration;
4. records whether it applied the reaction successfully;
5. dispatches only when the selected reaction is not `block`; and
6. publishes a causally linked completion observation after dispatch.

The monitor sees only the fields selected by its projection. It is unaware of
the adapter class and could consume the same canonical event from another
integration.

## Adapt it to another framework

Subclass `BaseAdapter` and put `request_decision_sync` or
`request_decision` immediately before a controllable effect. The reactions
reported by `supported_reactions` must be reactions that this exact boundary can
faithfully enforce. After arbitration, translate the selected reaction into the
framework's native behavior and call `record_intervention_sync` (or its async
counterpart).

Use `publish`/`emit` for passive observations and terminal events. Link terminal
events with `correlation=self.after(event)` so traces preserve causality.

Then register the class declaratively:

```yaml
adapters:
  custom:
    - id: my-framework
      factory: my_package.adapters:MyAdapter
      kwargs:
        adapter_id: production-agent
        decision_timeout_ms: 500
      enabled: true
```

Agentic-RV injects the deployment's `Runtime` as the first constructor
argument. Do not put `runtime` in `kwargs`. Validation checks the factory
signature, and construction checks that the returned object exposes the
expected adapter contract and retains the injected runtime.

## Boundary limitation

Only operations routed through the adapter are controlled. Calls that retain
and use an unwrapped framework client or invoke effects through another path
bypass this boundary. Place the adapter at the narrowest common effect boundary
and test that rejected operations never reach the underlying framework.

Run the focused tests with:

```bash
pytest -q tests/examples/test_custom_adapter_example.py
```
