# Wire schemas

These Draft 2020-12 JSON Schemas describe the public boundaries used by
Agentic-RV 0.1:

- `event-v1.schema.json`: canonical adapter event;
- `monitor-request-v1.schema.json`: projected/abstracted request delivered to
  a Python or HTTP monitor;
- `monitor-result-v1.schema.json`: native result returned by an external HTTP
  monitor, before normalization;
- `monitor-response-v1.schema.json`: normalized, auditable runtime response;
- `trace-record-v1.schema.json`: one line of the JSONL audit trace.

The schema identifiers are also exported as Python constants. A schema version
identifies one wire shape; incompatible changes require a new version.

The native result schema has two alternatives: a result with a required
`verdict`, or a no-verdict envelope containing only `schema_version`,
`monitor_id`, and `event_id`. Unknown and normalized-response fields are
rejected.

The deployment document is validated by the strict typed parser in
`agentic_rv.config`. Use `agentic-rv inspect` to obtain a fully expanded,
canonical deployment and `agentic-rv validate` for non-instantiating preflight
checks. Import resolution still executes trusted module top-level code.
