# Evaluation guide for the paper and artifact

This guide turns the implementation claims into experiments that can be
reproduced, inspected, and reported independently. It deliberately separates
four questions that would otherwise be hidden inside one ambiguous “overhead”
number:

1. Does the adapter produce a faithful canonical account of the boundary it can
   observe?
2. Can a monitor and its formal specification be reused without knowing the
   originating agent framework?
3. What latency and throughput cost does each part of the integration add?
4. Does a rejecting verdict arrive and take effect before the protected side
   effect?

The benchmark runner is under [`evaluation/`](../evaluation/). The complete
LangGraph/Reelay case study is under
[`examples/langgraph_incident_response_reelay/`](../examples/langgraph_incident_response_reelay/).
Its real Ollama model and Reelay monitor are fetched separately; neither is a
dependency or vendored component of Agentic-RV.

## Research questions

| ID | Question | Evidence |
| --- | --- | --- |
| RQ1 — trace fidelity | Does the canonical trace preserve the expected event lifecycle, order, causal identifiers, and intervention outcome at an instrumented boundary? | Deterministic conformance assertions and trace/replay equivalence |
| RQ2 — monitor portability | Can one unchanged monitor facade and Rye specification consume framework-neutral valuations? | The Reelay facade receives only the projected valuation; adapter and graph types do not enter the monitor |
| RQ3 — base overhead | What does event construction, interposition, sequencing, policy, and intervention recording cost before useful monitor work is added? | Native versus guarded/no-monitor measurements |
| RQ4 — monitor scaling | How does decision latency change with monitor count and synchronous evaluation? | Controlled 0/1/2/4/8-monitor conditions |
| RQ5 — data-path cost | How do payload size, projection, redaction, and trace writing affect cost? | Payload/projection and audit conditions |
| RQ6 — intervention | How long do permit and reject paths take, and is a blocked operation absent from the effect log? | Held-tool allow/block measurements plus an explicit pre-effect counter |
| RQ7 — substantive case study | Can a real formal monitor constrain a real LLM-driven multi-step agent and explain both safe and unsafe model-selected paths? | Iterative Ollama/LangGraph incident response with safe, missing-prerequisite, stale-prerequisite, and confidential-data scenarios |

These questions match the draft’s intended claims about trace fidelity, monitor
portability, runtime overhead, and intervention latency. They do not claim
visibility into code or network activity outside an installed adapter boundary.

## Install the evaluation environment

Create a dedicated environment so the experiment metadata and package versions
describe one controlled run:

```bash
python3.11 -m venv .venv-evaluation
source .venv-evaluation/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[all,dev,evaluation]"
```

The `evaluation` extra contains reporting dependencies only. Follow the case
study’s own README when the real Ollama/Reelay path is required. In particular,
do not add Ollama, model weights, or Reelay to the core or `all` extras.

## Smoke run versus paper run

Use the quick profile while changing the implementation:

```bash
python -m evaluation.benchmarks run \
  --profile quick \
  --output evaluation/results/quick
```

It verifies the pipeline and reporting code, but its small sample is not
publication evidence.

For a candidate paper run, use a quiet, thermally stable machine and the paper
profile:

```bash
python -m evaluation.benchmarks run \
  --profile paper \
  --output evaluation/results/paper-linux-x86_64
```

The runner writes raw observations before deriving summaries. Reports can
therefore be regenerated without rerunning the benchmark:

```bash
python -m evaluation.benchmarks report \
  --input evaluation/results/paper-linux-x86_64
```

Keep the entire result directory with the artifact. Do not retain only a plot:
the raw batches and metadata are needed to review or recompute every number.

## What is timed

The runner uses `time.perf_counter_ns()` for elapsed time and
`time.process_time_ns()` for process CPU time. Conditions run in fresh worker
processes and use a fixed seed to randomize their order. Each runtime is started
before its measured batches and flushed before it is closed.

The important boundaries are:

| Measurement | Included | Excluded |
| --- | --- | --- |
| Native callable | Python call and deterministic application work | Agentic-RV and monitor work |
| Guarded/no monitor | Adapter event construction, private-loop handoff, sequencing, policy, intervention outcome, and application work | Monitor projection/evaluation |
| Guarded/monitor | Guarded/no-monitor path plus subscription, projection, abstraction, invocation, normalization, and arbitration | Uninstrumented external services |
| Foreground observation | Event creation, sequencing, audit, projection, abstraction, and enqueue | Background monitor completion |
| Settled batch | Foreground work plus the final runtime flush | Runtime construction unless a cold-start experiment says otherwise |
| JSONL trace | Serialization and the configured Python file flush behavior | `fsync`, storage replication, or a durability guarantee |

`MonitorResponse.latency_ms` is useful diagnostic data, but it begins after a
monitor request leaves its serial queue. It excludes queue wait, projection,
policy, adapter reaction, and several other end-to-end costs. Do not subtract it
from end-to-end time and label the remainder “framework overhead”.

LangGraph graph-proxy cost and guarded-tool cost are kept as separate conditions.
A real workflow can incur both, so reporting only their combined value would
make it difficult to explain where the cost originates.

## Metrics and derived values

For a condition \(c\) and its declared native baseline \(b\), report both:

\[
\Delta_c = \bar{T}_c - \bar{T}_b
\]

and

\[
O_c = \frac{\bar{T}_c}{\bar{T}_b} - 1.
\]

The absolute increment \(\Delta_c\), normally in microseconds per operation, is
the primary result for no-op baselines. A percentage can look enormous when the
native operation is only a few nanoseconds, even if the absolute integration
cost is modest. For realistic application delays, show both.

The generated summary also includes throughput and process CPU time. Confidence
intervals are bootstrapped over worker-level aggregates rather than treating
every operation in one process as an independent machine sample. Keep the seed,
worker count, warm-up count, measured batches, and bootstrap sample count in the
reported method.

Tail figures must be labelled with the exact sampling unit produced by the
runner. A percentile of batch means is not an operation-level p99. If the paper
needs operation-level tail latency, run a dedicated campaign with enough
per-operation samples and retain those raw samples.

## Recommended paper artifacts

The main paper can usually fit these artifacts:

1. **Overhead decomposition plot:** native callable, guarded/no-monitor, one
   immediate monitor, and the external Reelay monitor.
2. **Scaling plot:** decision latency against monitor count.
3. **Data-path plot:** payload size against latency for selected projection and
   trace modes.
4. **Intervention table:** allow and block latency, decision counts, and zero
   executed blocked effects.
5. **Fidelity/portability table:** expected and observed lifecycle facts,
   strictly increasing sequences, causal linkage, equal monitor valuations, and
   unchanged monitor/specification.
6. **Case-study table:** model/digest, four incident-response action sequences,
   target-witness status, formal verdict, selected reaction, blocked action, and
   effects that actually occurred.
7. **Environment table:** hardware, OS, Python, Agentic-RV, SDK, Ollama, model
   manifest, quantization, Reelay, compiler, seed, and commit identifiers.

HTTP transport, asynchronous saturation, large replay traces, and full
cross-platform results are good appendix material when space is limited.

The plotting command produces editable vector output as well as a
submission-friendly raster form when Matplotlib is installed. Prefer the vector
file when composing the paper.

## Qualitative Ollama/LangGraph/Reelay case study

The case study uses a real local Ollama LLM, an iterative compiled LangGraph
agent loop, and a real Reelay `discrete_timed_monitor`. On every turn, Ollama
selects one next action through a strict state-dependent JSON Schema; LangGraph
routes the choice to a guarded effect and returns its observation to the model.
Its checked-in Rye property requires:

- a recent validated approval and a recent recovery checkpoint before a
  destructive remediation; and
- no secret-bearing external incident report.

The safe plan satisfies both clauses. The three unsafe plans isolate different
failure modes: missing approval, approval that is too old in the monitor’s
discrete time domain, and a confidential external report. The result records the
complete monitor verdict prefix and proves prevention by comparing attempted
operations with the application’s effect log.

Run the Ollama preflight first. It checks the server, exact model manifest
digest, generation configuration, and a real structured action. Record model
tag and digest, Ollama version, quantization, fixed seed/temperature/context,
prompt-protocol version, inference hardware, and every selected action.
Temperature zero does not make results portable across different runtimes or
hardware.

Then run Reelay’s subprocess preflight before the main process. Reelay `25.0.0`
does not fail safely for every malformed Rye expression; the case study
therefore accepts only its fixed, checksum-verified specification. Never pass
an agent-generated or remote specification string into the native constructor.

The formal time unit is one total valuation delivered to Reelay. It is not wall
time, an LLM turn, a LangGraph super-step, or the global canonical sequence.
Epsilon filtering would change bounded temporal distances, so this case study
sends a neutral, complete valuation for every guarded tool attempt in scope.

The model never receives approval credentials or report bodies and cannot emit
trusted monitor propositions. Application-owned code independently derives
tool identity, approval validity, checkpoint completion, and secret
classification. Invalid model JSON, unknown actions, extra safety fields,
timeouts, or an exhausted turn budget stop the agent without an unguarded
fallback.

Ordinary CI deliberately separates two claims:

- a loopback fake server and scripted action queue deterministically validate
  the production HTTP contract, graph routes, and formal enforcement;
- the opt-in live-Ollama run is the qualitative evidence that a real model
  participated.

Never present the scripted path as LLM evidence.

The monitor is reconstructed on reset because Reelay exposes no reset method.
Replay can re-evaluate recorded events, but it cannot change the historical
effects of a live execution.

## Reproducibility checklist

Before declaring a run paper-ready:

- [ ] Record the Agentic-RV commit and whether the checkout is dirty.
- [ ] Pin Python, LangGraph, MCP, A2A, and Reelay versions.
- [ ] Record Ollama version, exact model tag and manifest digest, quantization,
      prompt-protocol version, seed, temperature, context, and inference
      hardware for the qualitative study.
- [ ] Record the Reelay tag, exact commit, wheel hash, and platform.
- [ ] Record CPU model, architecture, logical/physical cores, RAM, OS/kernel,
      filesystem, virtualization/container status, and power mode.
- [ ] Disable avoidable background work and record CPU affinity/governor choices.
- [ ] Let the machine reach a stable temperature before measuring.
- [ ] Keep garbage collection enabled for the headline end-to-end result.
- [ ] Use a separate run for profilers or allocation tracing because they perturb
      short timings.
- [ ] Preserve raw CSV, derived CSV, metadata JSON, generated tables, plots, and
      the command line.
- [ ] Repeat the headline experiment on at least one x86-64 Linux and one ARM64
      environment if the paper makes a platform-general claim.
- [ ] Run all deterministic correctness tests in the same revision used for the
      measurements.

## Threats to validity and non-claims

- No-op workloads isolate integration cost but exaggerate relative slowdown.
  Pair them with deterministic 1–100 ms application work where relevant.
- An in-memory MCP transport or mock A2A transport isolates adapter cost; it is
  not a production-network benchmark.
- Loopback HTTP is a lower bound for a remote TLS monitor service.
- Reelay represents one monitoring library, one formalism family, and one native
  Python binding. It does not establish performance for every monitor.
- Thread scheduling, the GIL, core count, and whether native monitor code
  releases the GIL affect monitor-count scaling.
- A Python deadline is a best-effort policy boundary, not a hard real-time
  guarantee.
- Trace fidelity means fidelity at the installed boundary. It does not imply
  observation of opaque remote internals or calls that bypass the wrapper.
- File `flush()` is not `fsync`; the trace experiment is not a storage-durability
  result.
- A single host or a quick profile cannot support platform-general performance
  claims.
- The constrained four-scenario prompts demonstrate formal enforcement around
  model-selected actions; they do not establish general LLM planning quality.
- A scripted LLM validates conformance but is not evidence about a real model.
- Ollama/model latency is intentionally excluded from the RV-overhead headline;
  report it separately in the qualitative case evidence.

The benchmark method follows the general principles in Kalibera and Jones,
[“Rigorous Benchmarking in Reasonable
Time”](https://kar.kent.ac.uk/33611/), and reports multiple cost dimensions in
line with the concerns raised in
[“On Benchmarking for Concurrent Runtime
Verification”](https://pmc.ncbi.nlm.nih.gov/articles/PMC7978851/).
Instrumentation cost is reported separately because empirical RV studies have
shown that it can dominate monitor computation in some settings; see
[Guan and Legunsen, ISSTA
2024](https://www.cs.cornell.edu/~legunsen/pubs/GuanAndLegunsenRVOverheadStudyISSTA24.pdf).
