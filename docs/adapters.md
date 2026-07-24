# Adapters

Adapters connect concrete agent frameworks and protocols to Agentic-RV's canonical
event and decision pipeline. They are intentionally thin: an adapter understands
the boundary it wraps, while monitors and policy remain framework-independent.

Agentic-RV includes LangGraph, Model Context Protocol (MCP), and Agent2Agent (A2A)
client integrations plus `BaseAdapter` for any other system.

Upstream API references: [LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api),
[official MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk),
and [official A2A Python SDK](https://github.com/a2aproject/a2a-python).

## The essential integration rule

Enabling an adapter in `deployment.yaml` makes it available through `Deployment`.
It does **not** discover or patch graph, client, session, or tool objects:

```python
with Deployment.load("deployment.yaml") as deployment:
    adapter = deployment.get_adapter("langgraph")
    monitored_graph = adapter.wrap_graph(compiled_graph)
```

Only calls made through the wrapper, callback, interceptor, or custom boundary are
instrumented. Keeping the original object in use bypasses the adapter.

## Passive and interposing boundaries

| Boundary | Runtime event | Operation waits? | Can affect that operation? |
| --- | --- | --- | --- |
| Passive callback or wrapper mode | observation | no | no |
| Completion/error/cancellation/update | observation | no | no |
| Interposing wrapper before dispatch | decision | yes, to deadline | only through an advertised and implemented reaction |
| Async or late monitor response | post-hoc advisory | no longer | no retroactive prevention |

The built-in interposing boundaries implement `allow`, `log`, `block`, and where
the operation has a validated replacement shape, `replace`. A block raises
`OperationBlocked` before the underlying operation is called. Every attempted
reaction creates a `runtime.intervention` observation recording success or
failure.

Policy values such as `pause`, `request_approval`, `escalate`, `abort`, and
`compensate` are useful to custom adapters and post-hoc handlers, but the built-in
pre-effect wrappers do not claim to implement them.

## Deployment access

```yaml
adapters:
  langgraph:
    enabled: true
    adapter_id: main-graph
    decision_timeout_ms: 500
  mcp:
    enabled: true
    adapter_id: tool-session
    decision_timeout_ms: 500
    mode: interposing
  a2a:
    enabled: true
    adapter_id: peer-client
    decision_timeout_ms: 500
    mode: passive
  custom:
    - id: domain-agent
      factory: my_project.adapters:DomainAgentAdapter
      kwargs:
        adapter_id: application-domain-agent
        decision_timeout_ms: 500
      enabled: true
```

```python
with Deployment.load("deployment.yaml") as deployment:
    graph_adapter = deployment.langgraph
    mcp_adapter = deployment.mcp
    a2a_adapter = deployment.a2a
    domain_adapter = deployment.get_adapter("domain-agent")

    assert graph_adapter is not None
    assert mcp_adapter is not None
    assert a2a_adapter is not None
```

Properties return `None` for disabled adapters. `get_adapter(name)` instead raises
a configuration error for a disabled or unknown name. `deployment.adapters`
materializes all enabled built-in and custom adapters and returns a read-only
mapping.

Adapter construction is lazy; entering the deployment context eagerly constructs
and starts the shared runtime, not every adapter.

## Shared event context

All adapters create an `EventSource(adapter_type, adapter_id)`. Nested operations
inherit context through `contextvars`:

- `Scope`: `trace_id`, `run_id`, hierarchical path, node, and branch;
- `Correlation`: operation, parent event, causal event IDs, and protocol-specific
  IDs.

Built-in interposing wrappers bind a child context while invoking the underlying
operation. If a guarded LangGraph tool calls a wrapped MCP session, for example,
the MCP event inherits the active execution scope and causal link.

Custom application code can bind explicit context:

```python
from agentic_rv import Correlation, RuntimeContext, Scope, bind_context

context = RuntimeContext(
    scope=Scope(trace_id="trace-17", run_id="run-4", node="planner"),
    correlation=Correlation(operation_id="operation-9"),
)

with bind_context(context):
    monitored_graph.invoke({"messages": messages})
```

If no explicit context is bound, Agentic-RV attempts to discover an active
LangGraph configuration when LangGraph is installed.

## LangGraph

Install:

```bash
python -m pip install "agentic-rv[langgraph]"
```

Configure:

```yaml
adapters:
  langgraph:
    enabled: true
    adapter_id: application-graph
    decision_timeout_ms: 500
```

The adapter exposes three integration surfaces.

### Compiled-graph proxy

```python
with Deployment.load("deployment.yaml") as deployment:
    adapter = deployment.langgraph
    assert adapter is not None

    graph = adapter.wrap_graph(compiled_graph)
    result = graph.invoke(
        {"messages": messages},
        config={"configurable": {"thread_id": "thread-17"}},
    )
```

`adapter.wrap(graph)` is an alias for `wrap_graph`.

| Proxy method | Boundary |
| --- | --- |
| `invoke`, `ainvoke` | Interposing `langgraph.run` decision, then completion/error/cancellation observation. |
| `batch`, `abatch` | Interposing `langgraph.run` decision. |
| `stream`, `astream` | Interposing `langgraph.run` decision, passive stream observations and terminal lifecycle. |
| `update_state`, `aupdate_state` | Interposing `langgraph.state` decision. |
| `get_state`, `aget_state` | Passive `langgraph.state` start/complete/error observation. |
| `get_state_history`, `aget_state_history` | Passive `langgraph.checkpoint` start/observed/complete/error/cancelled lifecycle. |
| Other attributes/methods | Delegated to the wrapped object and not automatically instrumented. |

The proxy shallow-copies Runnable configuration before adding its callback
handler, so it does not mutate caller-owned configuration.

Graph replacement accepts:

- a direct new input value;
- `{"input": new_value}` or `{"inputs": new_value}`;
- `{"args": [...], "kwargs": {...}}` for a complete call replacement.

State-update replacement accepts a direct new `values` value,
`{"values": new_value}`, or the generic call envelope.

The application's replacement validator should narrow these general shapes to the
specific graph/state schema before policy returns `replace`.

### Guarded native tool

```python
def search(*, query: str) -> list[str]:
    return index.search(query)


guarded_search = adapter.guard_tool(search, name="search")
results = guarded_search(query="runtime verification")
```

Both synchronous and asynchronous callables are supported. The adapter creates a
`langgraph.tool` decision before calling the function and a completion,
error, or cancellation observation afterward. A block never calls the tool.

Tool replacement accepts:

- a mapping used as replacement keyword arguments;
- `{"args": [...], "kwargs": {...}}` for a complete call replacement.

### Passive callback handler

```python
result = compiled_graph.invoke(
    {"messages": messages},
    config={"callbacks": [adapter.handler]},
)
```

`adapter.callback_handler()` returns the same reusable object. It structurally
implements the LangChain callback surface without requiring the optional SDK at
module import time.

Representative callback events include:

| Kind | Typical phases |
| --- | --- |
| `langgraph.run`, `langgraph.node`, `langgraph.subgraph` | `start`, `complete`, `error` |
| `langgraph.model`, `langgraph.model.token`, `langgraph.model.stream` | `start`, `stream`, `complete`, `error` |
| `langgraph.tool`, `langgraph.retriever` | `start`, `complete`, `error` |
| `langgraph.agent.action`, `langgraph.agent` | `observed`, `complete` |
| `langgraph.route` | `selected` |
| `langgraph.checkpoint` | `observed` |
| `langgraph.interrupt`, `langgraph.custom`, `langgraph.text`, `langgraph.retry` | callback-specific observation phases |

Callback submissions are non-blocking and observation-only. Installing only the
handler cannot prevent a node, model, retriever, or tool invocation. Use the graph
proxy or `guard_tool` for the smaller set of true control points.

### LangGraph limitations

- Internal scheduling is visible only where LangChain/LangGraph emits callbacks.
- A callback start event is still passive; the callback contract has no portable
  replacement mechanism.
- Wrapper-level and callback-level events may both describe different layers of
  the same run. Use scope/correlation, not payload equality, to relate them.
- Only the proxy methods listed above are explicitly covered.
- Serialized payloads may replace opaque SDK objects with an
  `unserializable` marker.

## MCP

Install:

```bash
python -m pip install "agentic-rv[mcp]"
```

Configure:

```yaml
adapters:
  mcp:
    enabled: true
    adapter_id: application-mcp
    decision_timeout_ms: 500
    mode: interposing
```

Wrap the `ClientSession`-compatible object actually used by the application:

```python
async with Deployment.load("deployment.yaml") as deployment:
    adapter = deployment.mcp
    assert adapter is not None

    monitored = adapter.wrap_session(session)
    await monitored.initialize()
    result = await monitored.call_tool(
        "search",
        {"query": "runtime verification"},
    )
```

`adapter.wrap(session)` is an alias. The proxy supports async context-manager
delegation.

### Mode

`mode: interposing` creates held decisions before supported wire operations.
`mode: passive` emits a `before` observation and never changes arguments or
control flow. The programmatic `interpose=` argument on `wrap_session` can override
the configured mode for one proxy.

When neither `mode` nor `interpose` is configured, an enabled MCP adapter defaults
to interposing.

### Covered operations

| Session method | Kind | Interposing reactions | Follow-up |
| --- | --- | --- | --- |
| `initialize` | `mcp.initialize` | allow, log, block | complete/error/cancelled plus `mcp.capabilities` `negotiated` |
| `call_tool` | `mcp.tool.call` | allow, log, block, replace | complete/error/cancelled |
| `read_resource` | `mcp.resource.read` | allow, log, block, replace | complete/error/cancelled |

Other attributes and methods are delegated unchanged and are not instrumented.

The proxy preserves the original positional/keyword call shape, returned object,
exception, and cancellation on allow and passive paths. An MCP result reporting a
protocol-level `isError`/`is_error` is returned unchanged while its follow-up event
uses phase `error`.

### MCP replacement shapes

For `call_tool`, replacement may be:

```json
{"query": "safe query"}
```

as the new `arguments` mapping;

```json
{"name": "safe_tool", "arguments": {"query": "safe query"}}
```

as an explicit operation; or:

```json
{"args": ["safe_tool", {"query": "safe query"}], "kwargs": {}}
```

as a generic call envelope.

For `read_resource`, replacement may be a URI string, `{"uri": "..."}`, or the
generic call envelope. `initialize` deliberately does not advertise replacement.

### MCP limitations

- This is a client-session boundary, not an MCP server or transport proxy.
- Calls performed on the unwrapped session are invisible.
- Methods other than `initialize`, `call_tool`, and `read_resource` are delegated
  without instrumentation.
- Remote tool internals and downstream side effects remain opaque.

## A2A

Install:

```bash
python -m pip install "agentic-rv[a2a]"
```

Configure:

```yaml
adapters:
  a2a:
    enabled: true
    adapter_id: application-a2a
    decision_timeout_ms: 500
    mode: interposing
```

The adapter supports a proxy and the official interceptor shape.

### Client proxy

```python
async with Deployment.load("deployment.yaml") as deployment:
    adapter = deployment.a2a
    assert adapter is not None

    monitored = adapter.wrap_client(client)
    responses = [response async for response in monitored.send_message(request)]
```

`adapter.wrap(client)` is an alias. The proxy delegates async context management
and `close`. It preserves the wrapped SDK method's return shape; current A2A SDK
1.x `send_message` is an async iterator, as shown above.

Covered stable method names:

| Operation family | Methods | Kind |
| --- | --- | --- |
| Agent-card discovery | `get_agent_card`, `resolve_agent_card`, `get_card`, `get_extended_agent_card` | `a2a.discovery` |
| Message/task send | `send_message`, `send_message_streaming`, `send_streaming_message`, `send_task`, `send_task_streaming` | `a2a.message` |
| Task query/subscription | `get_task`, `list_tasks`, `get_task_status`, `subscribe`, `resubscribe` | `a2a.task` |
| Cancellation | `cancel_task` | `a2a.cancel` |

Unknown attributes and methods are delegated without instrumentation.

Both passive and interposing modes work like MCP. In interposing mode every
covered operation advertises allow, log, block, and replace. A programmatic
`interpose=` argument may override mode for one proxy.

For streaming methods, the proxy emits update events for yielded items and a
terminal completion, error, or cancellation event while preserving yielded
objects. It also extracts observable facets:

- `a2a.task` with phase `update`;
- `a2a.status` with phase `update`;
- `a2a.artifact` with phase `produced`;
- `a2a.failure` with phase `error` or `cancelled`.

### Official interceptor surface

When the SDK client factory accepts interceptors:

```python
interceptor = adapter.interceptor()
client = make_a2a_client(interceptors=[interceptor])
```

The object implements the official duck-typed `before(args)` and `after(args)`
shape. In interposing mode it may replace `args.input`.

If construction is already complete, `adapter.install_interceptor(client)` can
append to a client exposing a mutable `_interceptors` list. This intentionally
touches a private attribute and raises if the client does not expose it; prefer
passing `adapter.interceptor()` through the supported factory API.

The official interceptor contract does not call `after` for every transport
exception and does not expose an end-of-stream hook. Use the client proxy when
complete error, cancellation, and streaming lifecycle visibility is required.

### A2A replacement shapes

Replacement may be:

- a direct new request value;
- `{"request": new_request}`;
- `{"request": new_request, "context": new_context}`;
- `{"args": [...], "kwargs": {...}}`.

The official interceptor can apply only a shape that resolves to exactly one
request with no separate keyword arguments. The proxy supports the broader call
envelope.

### A2A limitations

- Coverage follows the stable method names listed above across supported SDK
  families; SDK-specific additions are delegated.
- Interceptor-only use has incomplete transport-error and stream-terminal
  visibility.
- The adapter observes a client boundary, not remote agent internals.
- A2A result structure varies by SDK version; facet extraction is best-effort and
  structural.

## Custom adapters

`BaseAdapter` provides canonical construction, context inheritance, runtime calls,
and intervention outcome recording.

### Declarative construction

Register a custom class or synchronous factory:

```yaml
adapters:
  custom:
    - id: domain-agent
      factory: my_project.adapters:DomainAgentAdapter
      kwargs:
        adapter_id: application-domain-agent
        decision_timeout_ms: 500
        endpoint:
          $env: DOMAIN_AGENT_ENDPOINT
      enabled: true
```

```python
with Deployment.load("deployment.yaml") as deployment:
    adapter = deployment.get_adapter("domain-agent")
    result = adapter.execute("read_database")
```

The `id` is the unique deployment lookup key. The optional `adapter_id` passed in
`kwargs` is the canonical `EventSource.adapter_id`; it may differ from the lookup
key.

Deployment invokes:

```python
DomainAgentAdapter(runtime=deployment.runtime, **resolved_kwargs)
```

`runtime` is reserved and cannot appear in configuration. Nested `$env` values are
resolved from the deployment's environment snapshot. Validation imports the
factory and checks its signature without invoking it. The factory runs on first
retrieval, must be synchronous, and must return the application-facing adapter
instance. That instance must satisfy the structural
`agentic_rv.protocols.SystemAdapter` contract:

- its `runtime` attribute is the exact injected deployment runtime;
- `adapter_id` and `adapter_type` are non-empty strings;
- `capabilities(event)` accepts one canonical event and returns a
  `frozenset[Reaction]`.

Construction validates the attributes and method signature without calling user
capability code. The deployment `id` remains the lookup key and may differ from
canonical `adapter_id`. Subclassing `BaseAdapter` is the simplest way to satisfy
this contract, but structurally compatible adapters are accepted.

Custom IDs must be unique and cannot be `langgraph`, `mcp`, or `a2a`. Custom
entries default to `enabled: true`, unlike built-in adapter sections.

Declarative construction removes manual runtime wiring, but it does not
automatically intercept the application. Production code must call this instance
at the protected boundary.

### Minimal interposing adapter

```python
from collections.abc import Callable
from typing import Any

from agentic_rv import Reaction
from agentic_rv.adapters import BaseAdapter
from agentic_rv.errors import OperationBlocked, ProtocolError


class ToolAdapter(BaseAdapter):
    adapter_type = "my_agent"

    def call(
        self,
        tool: Callable[..., Any],
        **kwargs: Any,
    ) -> Any:
        event, decision = self.request_decision_sync(
            kind="my_agent.tool.call",
            payload={
                "tool": getattr(tool, "__name__", type(tool).__name__),
                "arguments": kwargs,
            },
            supported_reactions=frozenset(
                {Reaction.ALLOW, Reaction.LOG, Reaction.BLOCK}
            ),
        )

        if decision.reaction is Reaction.BLOCK:
            self.record_intervention_sync(
                event,
                decision,
                success=True,
                details={"operation_dispatched": False},
            )
            raise OperationBlocked(
                f"blocked tool call: {decision.reason}",
                event_id=event.event_id,
                details=decision.to_dict(),
            )

        if decision.reaction not in {Reaction.ALLOW, Reaction.LOG}:
            self.record_intervention_sync(
                event,
                decision,
                success=False,
                details={"operation_dispatched": False},
                error="unsupported reaction",
            )
            raise ProtocolError(
                f"custom tool boundary cannot apply {decision.reaction.value}"
            )

        self.record_intervention_sync(
            event,
            decision,
            success=True,
            details={"operation_dispatched": True},
        )
        try:
            result = tool(**kwargs)
        except BaseException as exc:
            self.publish(
                kind="my_agent.tool.call",
                phase="error",
                payload={"error": exc},
                scope=event.scope,
                correlation=self.after(event),
            )
            raise

        self.publish(
            kind="my_agent.tool.call",
            phase="complete",
            payload={"result": result},
            scope=event.scope,
            correlation=self.after(event),
        )
        return result
```

The packaged
[`DemoAdapter`](../src/agentic_rv/examples/custom_adapter.py) and repository
[`examples/custom_adapter/`](../examples/custom_adapter/) form a runnable
configuration-and-use variant.

### Base methods

| Method | Purpose |
| --- | --- |
| `event(...)` | Construct without submitting a canonical event. |
| `after(event, ...)` | Build correlation for a terminal or causally downstream event. |
| `emit(...)` | Await acceptance of an observation, not monitor completion. |
| `publish(...)` | Submit an observation non-blockingly. |
| `request_decision(...)` | Async held decision. |
| `request_decision_sync(...)` | Blocking held decision for sync boundaries. |
| `record_intervention(...)` | Async outcome observation. |
| `record_intervention_sync(...)` | Blocking outcome observation. |
| `capabilities(event)` | Return the immutable event capability set. |

For an observation with broader post-hoc actions, construct it with
`event(posthoc_reactions=...)` and submit it through the runtime. Do not advertise
a post-hoc reaction unless the configured advisory handler can give it concrete
meaning.

Use `after(event)` for the complete, error, cancelled, or downstream event
caused by a prior event. It preserves the operation and protocol identifiers,
sets `parent_event_id` to the prior event, and appends that event to
`causal_event_ids`. Passing the prior event's correlation unchanged loses this
direct causal edge.

### Event-taxonomy guidance

Use stable, namespaced kinds:

```text
my_agent.run
my_agent.model.call
my_agent.tool.call
my_agent.message.send
```

Use lifecycle phases consistently:

```text
before
start
update
stream
complete
error
cancelled
```

Keep the semantic event kind stable across phases so one monitor subscription can
consume the complete prefix. Put SDK-specific method names and raw call shapes in
payload or metadata, not in unbounded dynamically generated kinds.

### Adapter conformance checklist

A new adapter should be tested for:

- exact positional/keyword argument preservation on allow and passive paths;
- exact return objects and yielded stream items;
- exception identity/semantics and cancellation propagation;
- no downstream call on block;
- validated and correctly shaped replacement;
- intervention outcome on success and failure;
- complete/error/cancelled terminal observations;
- monotonic correlation across nested adapter calls;
- no mutation of caller-owned configuration or payload objects;
- sync use from application threads and async use from application loops;
- unsupported-reaction handling;
- decision deadline expiry before startup, during monitoring, and during
  replacement validation;
- the specific SDK methods that are delegated and therefore invisible.

The test suite under [`tests/adapters`](../tests/adapters) provides deterministic
fake-boundary examples for all three built-ins.
