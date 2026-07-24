# Quantitative evaluation artifact

This directory contains a reproducible, fresh-process benchmark harness for the
runtime-overhead experiments described in the Agentic-RV paper. The runner,
statistics, Markdown/LaTeX output, and metadata collection use only the Python
standard library. Matplotlib is optional and is imported only while generating
plots.

The benchmark is deliberately separate from the package's correctness tests:
tests establish semantics, while this artifact estimates performance and its
uncertainty. Read [METHODOLOGY.md](METHODOLOGY.md) before interpreting numbers.

## Quick start

Run from the repository root in an environment containing Agentic-RV:

```bash
python -m evaluation.benchmarks run \
  --profile quick \
  --output /tmp/agentic-rv-evaluation-quick
```

The quick profile executes every available condition but uses only two fresh
workers and short batches. It verifies the artifact and gives exploratory
numbers; it is not evidence for a final paper claim.

For publishable measurements on an idle, controlled machine:

```bash
python -m evaluation.benchmarks run \
  --profile paper \
  --seed 20260723 \
  --output evaluation-results/paper-host-01
```

The output directory must not already contain `raw.csv`, `metadata.json`, or
`summary.csv`. The runner refuses to overwrite experimental data.

To regenerate derived artifacts without rerunning any benchmark:

```bash
python -m evaluation.benchmarks report \
  --input evaluation-results/paper-host-01
```

List conditions and optional dependency status:

```bash
python -m evaluation.benchmarks list
```

Select a subset with exact comma-separated names:

```bash
python -m evaluation.benchmarks run \
  --profile quick \
  --conditions direct.callable,langgraph.tool.m0,langgraph.tool.m1 \
  --output /tmp/agentic-rv-evaluation-tools
```

Profile settings can be explicitly overridden for artifact debugging:

```bash
python -m evaluation.benchmarks run \
  --profile quick \
  --workers 1 \
  --warmup-batches 0 \
  --batches 1 \
  --target-batch-ms 2 \
  --bootstrap-resamples 100 \
  --conditions direct.callable,langgraph.tool.m0 \
  --output /tmp/agentic-rv-evaluation-smoke
```

Any override must be disclosed if its output is used in a paper.

## What is measured

| Family | Conditions | Question |
| --- | --- | --- |
| Direct | `direct.callable` | How much does an uninstrumented no-op Python effect cost? |
| Monitor scaling | `langgraph.tool.m{0,1,2,4,8}` | How does a settled guarded-tool call scale with immediate held monitors? |
| Projection | `payload.{miss,header,full,hash}.{size}b` | How do payload size and the observation function affect a held decision? |
| Trace | `trace.{off,buffered,flush}` | What does JSONL audit recording add to an otherwise identical decision? |
| Intervention | `intervention.{allow,block}` | What is the cost of proceeding versus rejecting before the side effect? |
| Real LangGraph | `langgraph.graph.{native,proxy0,proxy1}` | What does the proxy add to a compiled one-node `StateGraph`? |
| Formal monitor | `reelay.{direct,agentic_rv}` | What does the held Agentic-RV pipeline add around the same fixed native Reelay update? |

`langgraph.graph.*` is skipped when LangGraph is not installed. The guarded-tool
cells use the Agentic-RV LangGraph adapter but do not require LangGraph itself,
because `guard_tool` wraps an ordinary callable through a stable integration
surface.

The block condition is also a semantic check: the worker fails if even one
rejected operation executes its side effect. Permitted tool and graph workers
similarly fail if their measured operation counts do not match.

### Trace modes

- `off` uses `NullAuditWriter`.
- `buffered` uses `JSONLTraceWriter(flush_each_record=False)` and flushes once at
  the end of every calibrated batch.
- `flush` uses `JSONLTraceWriter(flush_each_record=True)`.

Python file-object `flush()` is not `fsync()`. These conditions measure
serialization and userspace buffering/page-cache interaction, not durable
storage latency.

### Reelay

Reelay is not bundled and is not an Agentic-RV dependency. When the reviewed
external `reelay==25.0.0` distribution and native module are available, two
additional conditions are enabled:

- `reelay.direct` calls the case study's native `monitor.update(...)` hook with
  one fixed, total, neutral valuation;
- `reelay.agentic_rv` feeds the same valuation to the same fixed formal
  specification behind a synchronous held Agentic-RV decision.

The facade, specification checksum, valuation validator, and native constructor
are shared with `examples/langgraph_incident_response_reelay`. The worker checks
that every direct verdict is satisfied, every framework decision allows, and
the formal history contains every measured update. `reelay.agentic_rv` is
paired against `reelay.direct`.

An absent or wrong-version Reelay is reported in `metadata.json` and both cells
are skipped. Install it only in the documented isolated case-study environment.
Record the external commit, compiler/build configuration, platform wheel, and
preflight result with any paper measurement.

## Output

Each successful run produces:

| Path | Contents |
| --- | --- |
| `raw.csv` | One row per measured batch, including wall/CPU totals, normalized values, worker identity/order, loop count, runtime counters, trace bytes, and validation counters |
| `summary.csv` | One row per condition with worker-cluster confidence intervals and matched-worker overhead |
| `metadata.json` | Profile, seed, randomized schedule, clocks, hardware, OS, Python/package versions, repository commit/dirty state, and skipped optional conditions |
| `table.md` | Human-readable paper/result table |
| `table.tex` | Generated LaTeX `booktabs` table |
| `report.json` | Reporting parameters and plot status |
| `plots/*.png`, `plots/*.pdf` | Paper-ready plots when Matplotlib is available |
| `plots/SKIPPED.txt` | Explanation when optional plotting is unavailable |

On a worker failure, `metadata.json` is marked `failed` and `failures.json`
contains the condition, worker specification, traceback, and captured process
output. No summary is generated from an incomplete run.

Install Matplotlib only if plots are desired:

```bash
python -m pip install matplotlib
python -m evaluation.benchmarks report --input PATH
```

## Profiles

| Profile | Fresh workers/condition | Warm-up batches | Measured batches | Target/batch | Bootstrap |
| --- | ---: | ---: | ---: | ---: | ---: |
| `quick` | 2 | 1 | 2 | 10 ms | 1,000 |
| `paper` | 20 | 3 | 5 | 200 ms | 10,000 |

The loop count is calibrated independently in every worker. Setup, calibration,
warm-up, snapshotting, correctness checks, and teardown are excluded from the
timed batches.

## Reproducible paper run checklist

1. Pin Agentic-RV, Python, LangGraph, and any external monitor commits/versions.
2. Use a dedicated idle machine on mains power with a stable performance
   governor/frequency policy.
3. Record CPU affinity, Turbo/frequency policy, temperature, container/VM
   status, and filesystem. Some of these require host-level collection in
   addition to `metadata.json`.
4. Run the unmodified `paper` profile with a declared seed.
5. Retain `raw.csv` and `metadata.json`; tables and plots are reproducible
   derivatives.
6. Report absolute microseconds as well as relative overhead. A direct no-op
   denominator makes percentages intentionally very large.
7. Repeat headline cells on a second architecture/OS when possible.

## Test the artifact

The focused tests are under `tests/evaluation/`:

```bash
pytest -q tests/evaluation
```

The smoke test invokes the public CLI, launches fresh child workers, verifies
pre-effect blocking, and regenerates reports.
