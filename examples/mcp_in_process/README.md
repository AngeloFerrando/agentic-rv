# MCP — real client and server in one process

This example connects an official MCP `ClientSession` to an official low-level
`Server`, wraps that real client session with Agentic-RV, and demonstrates both
an allowed and a blocked tool call.

The client and server exchange normal MCP protocol messages through
`mcp.shared.memory.create_client_server_memory_streams`, the in-memory transport
provided by the official Python SDK. There is no fake client, network port, or
subprocess.

## Run it

From the repository root:

```bash
python -m pip install -e ".[mcp]"
python -m agentic_rv.cli validate examples/mcp_in_process/deployment.yaml
python -m examples.mcp_in_process.app
```

Using `python -m agentic_rv.cli` keeps the source checkout on Python's import
path while validation resolves the example-local monitor factory.

Expected output:

```json
{
  "advertised_tools": [
    "echo",
    "delete_records"
  ],
  "allowed_result": "runtime verification is active",
  "blocked_before_server": true,
  "runtime_decisions": 3,
  "server_executed_calls": [
    "echo"
  ],
  "server_name": "agentic-rv-example"
}
```

There are three decisions: the MCP initialization, the allowed `echo` call, and
the rejected `delete_records` call. The server execution log contains only
`echo`, proving that the deny decision occurred before the blocked request
crossed the client transport boundary.

## Follow the integration

1. [`mcp_server.py`](mcp_server.py) creates a real `mcp.server.Server`,
   advertises two tools, and records every tool handler invocation.
2. [`app.py`](app.py) creates the official paired memory streams, runs
   `Server.run(...)`, and opens a real `mcp.client.session.ClientSession`.
3. [`deployment.yaml`](deployment.yaml) enables the interposing MCP adapter and
   registers one synchronous monitor for `mcp.tool.call`.
4. The application obtains the configured adapter and wraps the exact session
   it will use:

   ```python
   monitored_session = deployment.mcp.wrap_session(session)
   ```

5. `initialize()` and `call_tool()` are invoked on `monitored_session`, never
   on the original session. The adapter emits canonical events and holds each
   supported pre-operation boundary while the runtime evaluates its monitors.
6. [`monitor.py`](monitor.py) receives only the projected canonical fields,
   including `payload.name`. It has no dependency on MCP and returns native
   `permit` or `reject` verdicts.
7. The normalizer maps those native values to Agentic-RV's common verdicts.
   The deployment policy maps a common rejection to `block`.
8. The adapter translates `block` into `OperationBlocked` before
   `ClientSession.call_tool(...)` sends the request.

## Experiments

- Remove `delete_records` from `blocked_tools` and observe it reach the server.
- Change `mode: interposing` to `mode: passive`. The monitor will observe calls,
  but it cannot prevent them because passive events are not held decisions.
- Set `runtime.trace.enabled: true` and add a unique `runtime.trace.path` to
  inspect the JSONL audit record. Traces contain raw canonical events and may
  contain sensitive payloads.
- Add `payload.arguments` to `projection.include` if a property needs tool
  arguments. This example intentionally follows least privilege and exposes
  only the tool name.

## Boundary and portability

This integration controls only calls made through the wrapped session.
`list_tools()` is delegated by the proxy and is not one of the adapter's
instrumented operations. Calls made directly on the original `ClientSession`,
other MCP methods, server-internal behavior, and downstream effects remain
outside this boundary.

The monitor itself is framework-independent. For a remote MCP server, replace
the in-memory streams with an SDK transport and wrap the resulting
`ClientSession` in exactly the same way.
