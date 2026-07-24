# Evaluation methodology

This document fixes the measurement boundary, experimental unit, estimands, and
statistical treatment used by `evaluation/benchmarks`. It should be cited or
included in an artifact appendix whenever generated numbers appear in a paper.

## Experimental unit and schedule

The independent experimental unit is a fresh operating-system process executing
one condition. Worker index `i` is reused across conditions only to form a
matched comparison; treatment and baseline still run in separate fresh
processes.

The coordinator constructs all `(condition, worker_index)` jobs and shuffles
them once with `random.Random(seed)`. It then executes the recorded schedule
sequentially, avoiding cross-condition CPU contention while interleaving
conditions against machine drift. The exact order and derived worker seeds are
stored in `metadata.json`.

Within a worker:

1. construct and eagerly start the case;
2. execute one priming operation;
3. auto-calibrate the number of operations in a settled batch;
4. destroy that calibration case;
5. construct a fresh measurement case;
6. execute the profile's untimed warm-up batches;
7. snapshot counters;
8. execute measured batches;
9. snapshot counters and check semantic invariants;
10. close all runtime threads and files.

Calibration doubles or scales loop count until one batch reaches at least 80%
of its target duration, with a cap of one million operations. The achieved loop
count is retained in every raw row. A slow condition may use one operation;
cheap conditions amortize clock and outer-loop overhead over many operations.

## Timing boundary

Every measured batch records:

```text
process_time_ns start
perf_counter_ns start
  repeat N:
    case.run_once()
  case.settle()
perf_counter_ns stop
process_time_ns stop
```

`perf_counter_ns()` supplies monotonic wall time. `process_time_ns()` supplies
aggregate CPU consumed by the client process, including its runtime/plugin
threads but excluding a separate external service process. Clock metadata is
recorded.

The following are excluded:

- Python/package import and case construction;
- runtime and monitor lifecycle startup;
- calibration and warm-up;
- pre/post counter snapshots;
- correctness validation;
- runtime/file close;
- report generation.

Cold-start cost is therefore not represented by this steady-state matrix and
must be measured separately if claimed.

### Settled work

`settle()` calls `Runtime.flush_sync()` for runtime-backed conditions. This is
essential for synchronous LangGraph wrappers: a permitted tool's terminal
observation and graph callback observations may be submitted with non-blocking
`publish()`. Measuring only the Python return would leave their processing
outside the batch and understate total work.

Thus the primary metric is **settled batch wall time per logical operation**,
not merely user-visible response latency. A separate foreground-latency
experiment would be needed to characterize asynchronous/advisory monitoring.

### Condition-specific boundaries

**`direct.callable`**

Increments an in-process side-effect counter. It has no event creation, runtime,
monitor, audit, or flush.

**`langgraph.tool.mK`**

Times a call through `LangGraphAdapter.guard_tool`, including:

- canonical decision-event construction;
- main-thread/private-runtime-loop round trip;
- sequencing and subscription/projection for each applicable monitor;
- immediate native-async monitor invocation and normalization;
- policy selection;
- synchronous intervention-outcome ingestion;
- permitted callable execution;
- completion publication and batch-end drain.

For `m0`, the runtime/policy/intervention path remains active but no monitor is
registered. The monitors are native `async def` objects returning immediately;
the experiment does not include a deliberately delayed oracle or the extra
fresh daemon thread used for a synchronous Python monitor function.

**`payload.*`**

Times `BaseAdapter.request_decision_sync()` with event construction inside the
loop. It includes sequencing, the selected projection/redaction, immediate
monitor execution where applicable, and policy selection. It does not apply or
record an adapter intervention after the returned decision.

- `miss`: a monitor worker exists, but its subscription does not match.
- `header`: includes event envelope fields but no payload path.
- `full`: `allow_all=True`.
- `hash`: selects the payload and SHA-256-redacts its blob.

The source payload string is allocated once before timing. Agentic-RV's own
conversion, freezing, copying, and hashing occur inside the measurement.

**`trace.*`**

Times an identical held `BaseAdapter` decision with one immediate monitor.
Event, monitor-response, and decision records are therefore eligible for audit.
`settle()` flushes the runtime/audit sink once per batch. Per-record `flush`
means Python userspace flush, not `fsync` and not a durability guarantee.
Temporary trace files exist only for the worker; their measured byte deltas are
copied into `raw.csv`.

**`intervention.allow` and `intervention.block`**

Use the same guarded callable and one immediate held monitor. The permit path
executes the counter effect and publishes a completion event. The reject path
records a successful block outcome, raises `OperationBlocked`, and catches it
outside the adapter. A worker is rejected if a blocked side effect executes.
Because the lifecycle differs, block-versus-allow is an intervention comparison,
not an estimate of monitor computation.

**`langgraph.graph.*`**

Invokes a real compiled, deterministic, one-node `StateGraph`.

- `native`: direct graph invocation with no Agentic-RV runtime;
- `proxy0`: graph proxy and callbacks with no monitor;
- `proxy1`: proxy plus one immediate monitor subscribed to `langgraph.run`.

Proxy conditions include the graph-level held decision, callback observation
pipeline, intervention outcome, terminal publication, and settled drain.
LangGraph's own execution is present in all three.

**`reelay.*`**

These cells exist only when the externally installed distribution is exactly
the reviewed Reelay 25.0.0 version. Both use the case study's checksummed Rye
specification, native constructor, total-valuation validator, and a repeated
neutral `triage_incident` valuation.

- `direct` times the native `monitor.update(...)` hook and Boolean result check.
- `agentic_rv` times canonical decision construction, projection/abstraction,
  the synchronous formal-monitor facade, normalization, policy selection, and
  batch drain. It does not record a concrete adapter intervention after the
  returned allow decision.

The Agentic-RV facade has a synchronous `evaluate` method. The runtime therefore
includes its daemon plugin-thread dispatch in the end-to-end treatment, while
the direct baseline does not. This is part of the deployed integration cost,
not pure Reelay computation, and must be described that way.

## Metrics and estimands

For each measured batch, raw data retain total and per-operation wall/CPU time.
The condition point estimate is:

1. arithmetic mean of batches within each worker;
2. arithmetic mean of those worker means.

Every independent process therefore has equal weight regardless of its
calibrated loop count.

Reported descriptive values are:

- mean settled wall and CPU nanoseconds per operation;
- median and p95 across batch-normalized observations (these are explicitly
  **batch p95**, not per-operation tail-latency percentiles);
- reciprocal throughput based on mean wall time;
- events, responses, decisions, and trace bytes per measured operation;
- worker peak resident-set size (descriptive only).

The primary treatment effects are:

```text
absolute overhead = mean(treatment) - mean(baseline)
relative overhead = (mean(treatment) / mean(baseline) - 1) × 100%
```

Absolute nanoseconds/microseconds are primary for no-op baselines. Relative
overhead can be millions of percent when the denominator is a tens-of-
nanoseconds callable; this is mathematically correct but rarely operationally
informative.

## Confidence intervals

The harness uses a non-parametric worker-cluster bootstrap:

1. reduce each worker to its batch mean;
2. sample workers with replacement;
3. calculate the resampled mean;
4. repeat 1,000 times for `quick` or 10,000 times for `paper`;
5. report percentile 2.5% and 97.5% endpoints.

For overhead, treatment and baseline are matched by worker index. Each bootstrap
draw samples matched indices and computes the difference and ratio of the two
resampled means. `paired_workers` exposes the number of available pairs.

With one debug worker, an interval degenerates to the point value and must not
be interpreted as uncertainty evidence. The `paper` profile uses 20 workers.
The harness emphasizes effect sizes and confidence intervals rather than
null-hypothesis significance tests.

Batch medians and p95 values are descriptive; their batches are nested within
workers. They are not presented with an independence-based interval.

## Profile rationale

The `paper` profile uses 20 independent processes, three warm-up batches, five
measured batches, at least approximately 200 ms per settled batch, and 10,000
bootstrap draws. This normally completes the core matrix locally in reasonable
time while exposing between-process variation.

The `quick` profile reduces those budgets solely for artifact exploration. Its
results should not be copied into the paper.

If pilot results show a primary paper interval is too wide, increase the number
of workers uniformly and disclose the predeclared rule. Do not repeatedly add
workers only until a preferred result appears.

## Interpreting runtime counters

Runtime counters are sampled after warm-up and after measurement, then
differenced. They validate the work represented by the timing:

- `events`, `decision_events`, and `observation_events`;
- monitor responses, errors, timeouts, late responses, and dropped deliveries;
- decisions;
- trace bytes;
- side-effect, block, and graph-invocation counts.

Counter sampling itself is outside the timed region. Metric columns are repeated
on each batch row for that worker; summary code consumes only one copy per
worker.

`MonitorResponse.latency_ms` is intentionally not the primary timing metric. In
the implementation it starts after monitor queue dequeue and excludes projection,
queue wait, normalization, policy, decision audit, and adapter intervention.
Subtracting it from end-to-end latency would not yield a defensible framework
cost.

## System controls and metadata

The harness records what can be collected portably: host/OS/architecture, CPU
model/count, physical memory where available, Python clocks/build, installed
package versions, Git commit/branch/dirty state, optional dependency status,
seed, and schedule.

For a paper run, additionally control and record:

- bare metal versus VM/container;
- CPU pinning and isolated core, if used;
- frequency governor, P/C states, and Turbo policy;
- mains power and thermal state;
- NUMA placement and simultaneous multithreading;
- background load;
- filesystem and storage mount;
- external monitor server placement and CPU consumption.

Run all compared conditions on the same machine and software environment. The
coordinator is intentionally sequential because concurrent workers would turn
CPU contention into an uncontrolled factor.

## Threats to validity

- The no-op callable magnifies relative overhead and is not an LLM/tool workload.
  Report absolute cost and, in a separate macro/case-study experiment, amortized
  overhead for realistic operation durations.
- One machine does not establish cross-platform behavior. Repeat headline
  conditions on a second CPU/OS architecture where possible.
- Immediate monitors isolate framework cost but do not represent expensive
  formal monitor computation.
- The graph is deterministic and minimal. Real graph topology, checkpointing,
  model calls, and tool latency change amortization.
- CPU time excludes any out-of-process HTTP/Reelay service.
- JSONL measurements interact with the OS page cache and do not use `fsync`.
- `ru_maxrss` is process-lifetime peak RSS, not incremental allocation per
  condition, and is reported descriptively.
- Package/API behavior can change. Pin every dependency and retain metadata.
- The runtime uses Python threads and a private event loop; results depend on
  scheduler, GIL behavior, and core topology.
- Settled throughput and foreground response time answer different questions.
  This artifact reports the former.
- Internal timing probes can perturb sub-millisecond paths. The harness uses
  black-box boundaries and calibrated batches to reduce this effect.
- A dirty repository is recorded but weakens reproducibility; archive the exact
  source tree or run a committed artifact.

## Paper use

A defensible main table should include, at minimum:

- native graph, proxy with zero monitor, and proxy with one monitor;
- direct callable and guarded tool with zero/one monitor;
- monitor count scaling;
- trace off/buffered/flush;
- one representative payload-size/projection comparison;
- direct Reelay update versus the held integration when the external dependency
  is present;
- absolute mean overhead with 95% CI, relative overhead, and events/operation.

Use `table.tex` as a starting point, not as an invitation to include every cell
in the main body. Full results and `raw.csv` belong in the artifact appendix.

Suggested figure interpretations:

- `monitor_scaling`: runtime scaling with independently registered immediate
  held monitors;
- `payload_projection`: cost of event size and observation policy;
- `trace_modes`: userspace audit overhead;
- `langgraph_graph`: native versus interposed real framework execution;
- `intervention`: cost difference between allow and pre-effect rejection.
- `reelay_integration`: direct formal-monitor update versus its held
  Agentic-RV integration.

Do not describe an observed deadline or intervention latency as hard real-time,
and do not generalize a single external formal monitor to all monitoring
formalisms.
