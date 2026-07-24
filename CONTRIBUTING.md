# Contributing

Agentic-RV is deliberately small at its core. Contributions should preserve the
separation between agent/protocol adapters, the canonical event layer, monitor
oracles, policy, and backend-specific intervention.

## Development setup

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[all,dev]"
ruff check src tests examples evaluation
ruff format --check src tests examples evaluation
mypy src/agentic_rv
pytest --cov=agentic_rv --cov-branch
```

Python 3.11 is the compatibility floor. CI also exercises Python 3.12–3.14 and
the supported optional SDK ranges.

## Change expectations

- Add a regression test for every behavioral change.
- Keep optional SDK imports out of package import paths. The core must remain
  usable without LangGraph, MCP, or A2A installed.
- Preserve the versioned wire schemas or introduce a new explicit version.
- Never make a prevention claim at an observation-only boundary.
- Keep monitor inputs least-privileged. New payload fields must not bypass the
  configured projection/redaction step.
- Maintain exact argument, return-value, exception, cancellation, and streaming
  behavior in transparent adapter paths.
- Document failure and deadline semantics when adding a control boundary.

## Adding an adapter

Start from `agentic_rv.adapters.BaseAdapter`. An adapter should:

1. emit a documented canonical event taxonomy;
2. preserve execution scope and causal/protocol identifiers;
3. distinguish passive observations from held decision points;
4. advertise only reactions it can actually implement;
5. record every attempted intervention as an outcome event;
6. state the SDK boundaries it cannot observe or interpose.

Adapter-specific dependencies belong in a named optional extra. Tests should use
deterministic fakes for boundary semantics and a guarded smoke test against the
real supported SDK.

## Adding monitor backends or normalizers

Monitors remain user-owned or externally hosted. A transport contribution must
implement the public request/response protocol, respect the absolute request
deadline, bound input/output resources, and avoid exposing credentials in logs
or representations. Native verdicts must be normalized explicitly; silently
guessing their meaning is out of scope.

## Evaluation changes

Use the `quick` benchmark profile for local and CI smoke checks only. It keeps
feedback fast, but its small sample is not publication evidence. Paper-facing
results should use the `paper` profile, retain the generated raw observations,
metadata, seeds, and failure records, and write to a fresh output directory so
an earlier run is never silently replaced.

The `evaluation` extra contains optional reporting dependencies such as
Matplotlib; it does not install an external monitor. Reelay deliberately stays
outside every Agentic-RV extra so the core project remains monitor-agnostic.
The case study also keeps Ollama and model weights external. It owns the exact
model-manifest lock, structured action protocol, Reelay hash lock, fixed
specification, subprocess preflights, and Linux integration tests. Update those
pieces together; never pass agent-generated Rye text directly to the native
monitor or let model output set trusted safety propositions.

## Pull requests

Keep changes focused. Include:

- the use case and guarantee boundary;
- tests for success, error, timeout, cancellation, and shutdown where relevant;
- documentation for new public behavior;
- migration notes for configuration or wire-schema changes.

Please do not include generated environments, traces, credentials, or monitor
artifacts containing private agent payloads.
