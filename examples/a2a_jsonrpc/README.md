# A2A JSON-RPC client

This example monitors a real client from the official A2A Python SDK. It uses:

- official protobuf `SendMessageRequest` and `SendMessageResponse` values;
- the official `ClientFactory`, `BaseClient`, and JSON-RPC transport;
- Agentic-RV's interposing `A2AClientProxy`;
- a deterministic `httpx.MockTransport` in place of the public network.

The mocked HTTP boundary keeps the example fast and repeatable, but the A2A
client, JSON-RPC serialization, and Agentic-RV integration are the real SDK
implementations.

## Run

From the repository root:

```bash
python -m pip install -e ".[a2a]"
python -m agentic_rv.cli validate examples/a2a_jsonrpc/deployment.yaml
python -m examples.a2a_jsonrpc.app
```

Expected result:

```json
{
  "allowed_reply_id": "reply-1",
  "blocked": true,
  "transport_calls": [
    "SendMessage"
  ]
}
```

Two messages are attempted. The permitted message reaches the real JSON-RPC
transport. The blocked message raises `OperationBlocked` before HTTP dispatch,
so there is only one transport call.

## What to inspect

1. [`deployment.yaml`](deployment.yaml) subscribes the monitor to
   `a2a.message`.
2. Its projection exposes only the message identifier and parts.
3. [`monitor.py`](monitor.py) returns native `permit` or `reject` values.
4. [`app.py`](app.py) wraps the official client returned by `ClientFactory`.
5. The adapter emits a held decision before `SendMessage`, and the runtime
   selects only a reaction supported by that boundary.

For a real remote agent, replace `httpx.MockTransport` with a normal
`httpx.AsyncClient` and obtain or resolve the remote `AgentCard`. The monitoring
configuration and `deployment.a2a.wrap(client)` call stay the same.

## Boundary and limitations

Agentic-RV controls only covered calls made through the wrapped client. Direct
calls on the original client, SDK methods outside the adapter's documented
coverage, the remote agent's internal planning, and effects performed after the
remote peer accepts a permitted message are outside this boundary.

`httpx.MockTransport` models the remote HTTP peer; it does not exercise a live
A2A server deployment, authentication, TLS, discovery endpoint, or network
failure behavior. The official client factory, protobuf values, JSON-RPC
serialization, response stream, and Agentic-RV proxy are real. Test those omitted
operational concerns against the actual remote agent before making deployment
claims.

Run the focused test with:

```bash
pytest -q tests/examples/test_a2a_jsonrpc_example.py
```
