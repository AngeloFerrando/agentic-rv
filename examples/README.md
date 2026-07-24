# Runnable examples

Each example is a self-contained Python package with its own application,
monitor or monitor service, deployment file, README, and focused tests. Start
with the LangGraph quickstart, then follow the
[guided tutorial](../docs/tutorial.md).

The core learning examples are deterministic and local: they require no model
provider, API key, public service, or production data. The optional capstone is
the deliberate exception—it runs a real local Ollama model and a real external
Reelay monitor, with an explicit scripted LLM available only for CI.

## Recommended order

| Example | What it teaches | Extra |
| --- | --- | --- |
| [`langgraph_quickstart/`](langgraph_quickstart/) | Real compiled graph, Python monitor, validation, allow, and pre-effect block | `langgraph` |
| [`langgraph_monitor_pipeline/`](langgraph_monitor_pipeline/) | Projection, hash/mask/drop, abstraction, epsilon, state, lifecycle, and native normalization | `langgraph` |
| [`langgraph_policy_and_failures/`](langgraph_policy_and_failures/) | Multiple monitors, sync/async participation, arbitration, failure handling, and advisory results | `langgraph` |
| [`langgraph_replacement/`](langgraph_replacement/) | Untrusted replacement proposal plus trusted validation and guarded-tool substitution | `langgraph` |
| [`langgraph_trace_replay/`](langgraph_trace_replay/) | Versioned JSONL audit, state reset, and offline monitor replay | `langgraph` |
| [`langgraph_http_monitor/`](langgraph_http_monitor/) | Real HTTP monitor client/server boundary controlling a LangGraph tool | `langgraph` |
| [`mcp_in_process/`](mcp_in_process/) | Official MCP client/server and SDK in-memory transport with pre-transport blocking | `mcp` |
| [`a2a_jsonrpc/`](a2a_jsonrpc/) | Official A2A client factory, protobuf messages, JSON-RPC, and pre-dispatch blocking | `a2a` |
| [`custom_adapter/`](custom_adapter/) | Extending Agentic-RV for a framework with no built-in adapter | core only |

### Advanced optional capstone

[`langgraph_incident_response_reelay/`](langgraph_incident_response_reelay/)
combines a real Ollama-controlled LangGraph agent loop with an external Reelay
temporal monitor. It covers schema-constrained model actions, safe and unsafe
paths, missing and stale prerequisites, confidential-data handling, pre-effect
intervention, and sanitized model/formal-verdict evidence. Complete the
ordinary LangGraph and HTTP-monitor examples first.

The capstone uses an exact Ollama model-manifest lock plus its own hash-pinned
Reelay dependency and subprocess preflights. Neither external component is
installed by `agentic-rv[all]`, `agentic-rv[dev]`, or
`agentic-rv[evaluation]`; follow the capstone README rather than adding them to
a general application environment. The Reelay wheel lock targets CPython 3.11
on manylinux x86-64 and AArch64.

## Install and validate

For the complete learning path:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[all,dev]"
pytest -q tests/examples
```

Every example README gives its individual validation and execution commands.
From a source checkout they use:

```bash
python -m agentic_rv.cli validate examples/EXAMPLE/deployment.yaml
python -m examples.EXAMPLE.app
```

The module form keeps the repository root on Python's import path while
validation resolves factories from the example package. In an installed
application where the monitor package is installed, the equivalent
`agentic-rv validate ...` console command is sufficient.

## What “real integration” means here

- LangGraph examples import `StateGraph`, compile it, and invoke the compiled
  graph through Agentic-RV's graph proxy. Guarded callables are the actual
  functions installed in graph nodes.
- The MCP example uses the official `Server`, `ClientSession`, protocol types,
  and the official SDK's in-memory transport. The blocked request never reaches
  the server handler.
- The A2A example uses the official `ClientFactory`, client transport, protobuf
  request/response models, and streaming `send_message` shape. Only the remote
  HTTP peer is replaced with deterministic `httpx.MockTransport`.
- The HTTP-monitor example uses Agentic-RV's production HTTP monitor client and
  a real loopback HTTP server on an ephemeral port.

This keeps the examples fast enough for CI while exercising actual framework
and protocol surfaces instead of look-alike test doubles.

The capstone is the deliberate exception to the shared dependency environment:
the real agent runs locally through Ollama, while the model manifest and
third-party formal monitor are pinned and preflighted. Ordinary CI uses the
production Ollama HTTP client against a loopback fake server and an explicitly
labelled scripted model for deterministic enforcement paths; the opt-in live
test is the evidence that a real LLM participated.

Upstream references:

- [LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api)
- [MCP Python SDK client documentation](https://py.sdk.modelcontextprotocol.io/client/)
- [Official A2A Python SDK](https://github.com/a2aproject/a2a-python)
- [Ollama structured outputs](https://docs.ollama.com/capabilities/structured-outputs)

For the `0.1.0` development snapshot, the complete suite was verified on
2026-07-23 with LangGraph 1.2.9, MCP 1.28.1, and A2A SDK 1.1.2. The supported
ranges in `pyproject.toml` remain authoritative; CI exercises the examples so
upstream API drift is detected.

## Reusing an example

Copy the nearest folder and replace only the application-specific pieces:

1. move the monitor into an importable application package;
2. update its `factory` target and arguments in `deployment.yaml`;
3. subscribe to the canonical event kinds the monitor understands;
4. project only the fields the monitor is authorized to receive;
5. map every native verdict into the common verdict domain;
6. wrap the exact graph, tool, session, client, or custom boundary the
   application actually invokes; and
7. keep the allow-path transparency and rejected-side-effect assertions from
   the example tests.

The monitor does not need to import LangGraph, MCP, or A2A. Framework-specific
work belongs in the adapter; monitor-specific work belongs behind projection,
abstraction, and normalization.
