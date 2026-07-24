# LangGraph example — validated replacement

This example shows the complete replacement path on a real compiled LangGraph
`StateGraph`. A transfer of `40` is allowed unchanged. A requested transfer of
`250` is rejected by the monitor, capped to `100`, validated by trusted
application code, and only then passed to the guarded function.

It runs locally and deterministically. There is no model, API key, remote
service, or real financial operation.

## Run it

From the repository root:

```bash
python -m pip install -e ".[langgraph]"
python -m agentic_rv.cli validate examples/langgraph_replacement/deployment.yaml
python -m examples.langgraph_replacement.app
```

Expected output:

```text
ALLOW: sent:40:to:alice
REPLACE: requested 250, executed sent:100:to:bob
EXECUTED CALLS: [{"amount": 40, "recipient": "alice"}, {"amount": 100, "recipient": "bob"}]
```

## Inspect the trust boundary

Read these files in order:

1. [`deployment.yaml`](deployment.yaml) enables replacement and connects both
   import targets.
2. [`monitor.py`](monitor.py) contains the monitor's untrusted proposal and the
   application's trusted validator.
3. [`app.py`](app.py) puts the guarded function into a real graph and proves the
   arguments that actually execute.

Replacement is deliberately not a monitor-only power. All of these gates must
agree:

1. policy selects `replace`;
2. `allow_replacement_proposals` is enabled;
3. a decisive monitor returns a non-null proposal and authorizes `replace`;
4. the trusted validator accepts and reconstructs the proposal;
5. the active adapter boundary advertises and implements replacement.

The validator is the security boundary. This one prevents a monitor from
redirecting the transfer, checks the amount's exact type and range, and returns a
new dictionary rather than trusting the proposal object.

If validation fails or no proposal exists, Agentic-RV never emits a
`reaction=replace` decision without a payload. When `reject_reaction` itself is
`replace`, the concrete fallback is `block`, followed by the ordinary monitor
authorization and adapter-capability checks. Include `block` in the decisive
monitor's `allowed_reactions` if that is the required failure behavior.

## Experiment

Change the monitor's configured `maximum` to `75` without changing
`MAX_TRANSFER` in `monitor.py`. The monitor will propose `75`, and the trusted
validator will accept it because it is below the application-owned hard limit.

Then try changing the proposal's recipient in `TransferLimitMonitor.evaluate`.
The validator raises, and the guarded function is blocked rather than called
with redirected arguments.

Run the focused test with:

```bash
pytest -q tests/examples/test_langgraph_replacement.py
```
