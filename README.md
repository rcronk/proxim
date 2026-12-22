# proxim

**Simulate, characterize and optimize systems, with an AI agent in the loop.**

proxim models a system as a graph of components with ports: a CI/CD pipeline, a storage
stack, a network path, a packing line. Each component's behavior is parameterized from a
spec sheet or from measurements of the real thing. The simulator runs the system in virtual
time, reports statistics, ranks bottlenecks, runs controlled experiments, and validates its
predictions against reality. Everything is reachable from Python, a CLI, and an MCP server
so an agent can drive the whole loop:

```
observe real system -> import measurements -> build calibrated model
-> validate against reality -> experiment / optimize in simulation
-> recommend changes with expected gain and uncertainty
-> apply to real system -> measure -> compare predicted vs actual -> recalibrate
```

Status: v1.0. All "Must" requirements in [REQUIREMENTS.md](REQUIREMENTS.md) are implemented
and each is traced to a test (`uv run pytest`, 194 tests).

## Install

Needs Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/rcronk/proxim && cd proxim
uv sync --all-extras          # core + mcp + optuna + matplotlib
uv run pytest -q
uv run proxim --help
```

## Five-minute tour

Run a shipped example and read the report:

```bash
uv run proxim run examples/ci_pipeline.yaml --duration "24 h" --warmup "2 h"
```

You get a Markdown report with per-kind latency percentiles, per-component utilization,
queue lengths and waits, a ranked bottleneck list, stability warnings, and the critical path
through the pipeline's DAG. Add `--format json` for the machine-readable form.

Ask which change would help most (seeded replications, confidence intervals, paired
comparison with common random numbers):

```bash
uv run proxim sensitivity examples/ci_pipeline.yaml --duration "24 h" --warmup "2 h" \
    --objective items.job.latency.p95 --replications 3
```

Search a parameter space under a constraint:

```bash
uv run proxim optimize examples/ci_pipeline.yaml --duration "24 h" --warmup "2 h" \
    --objective items.job.latency.mean \
    --space '{runners.capacity: {type: int, low: 2, high: 12}}' \
    --constraints '[{metric: components.runners.utilization, min: 0.35}]' --method bayesian --trials 12
```

Bring in real data, fit distributions, and get library specs with measurement provenance:

```bash
uv run proxim import github_actions jobs.json --out run.json     # or gitlab_ci, fio, iperf3, ping, csv
uv run proxim propose run.json --prefix myrepo --save
uv run proxim specs list --prefix myrepo/
```

The full loop as a script: [examples/closed_loop.py](examples/closed_loop.py).

A latency-bound distributed system rather than a throughput-bound one, parameterized
from a real system's logs: [examples/home_projects.yaml](examples/home_projects.yaml)
(phone, cloud droplet, polling PC and the timers between them). Its report ends with a
**latency breakdown** that attributes end-to-end latency to each stage, which is what
finds the bottleneck when every component is nearly idle:

```bash
uv run proxim run examples/home_projects.yaml --duration "14 d" --warmup "1 d"
uv run proxim experiment examples/home_projects.yaml --duration "28 d" --warmup "1 d" \
    --scenario base --scenario "both_1min:brain_poll.period=60;droplet_sync.period=65" \
    --metric items.event.latency.mean --metric items.event.latency.p95
```

Both home-projects examples are built from measurements. The loop model's specs come from
the repository's git history (event commit times and the apply-status history, extracted
into [examples/data/home_projects_timings.csv](examples/data/home_projects_timings.csv)),
plus timer definitions read as datasheet values; the brain poller's per-tick overhead was
calibrated against the measured event-commit-to-run-start wait, and
[examples/home_projects_compare.py](examples/home_projects_compare.py) checks the model
against those measurements (VAL-1).

The same path from raw CI history to a model, with no hand-typed distributions:
[examples/home_projects_ci.yaml](examples/home_projects_ci.yaml) references specs that
`proxim propose` wrote into [examples/library/](examples/library/) from a repository's
GitHub Actions job list (step durations, runner-assignment waits and the push arrival
process, each with measurement provenance). A model file names its own spec directories
with `library: [./library]`, resolved relative to the file.

## Concepts

| Term | Meaning |
|---|---|
| Component | A unit of behavior with named input and output ports, parameters, and collected metrics. |
| Composite | A component whose behavior is an internal topology; children can reference its parameters with `$name`. |
| Item | The thing that flows: job, request, packet, box. Carries `kind`, `priority`, `size`, `work`, `attrs`, history. |
| Connection | Output port to input port, with a queue: capacity, discipline (fifo, lifo, priority, random), block or drop on full. |
| Resource | Shared capacity: exclusive, counted (N slots), processor sharing (rate split among users), with priority and preemption. |
| Spec | A named parameter set for a component type with provenance (datasheet, measurement, estimate), stored as YAML. |
| Model | Components, connections, resources. Lossless YAML round trip. |
| Scenario / Experiment | A model plus overrides; N seeded replications per scenario with the same seeds across scenarios. |
| Distribution | constant, uniform, normal (truncated), lognormal, exponential, gamma, Weibull, triangular, Erlang, choice, empirical, scaled; or an expression over item and component state. |

### Component types

| Type | Ports | What it does |
|---|---|---|
| Source | out | Generates items: interarrival distribution, kind, size, work, priority, attrs, count, start; `profile` (24 hourly weights) for a time-of-day pattern, or `schedule: ["07:07"]` for daily clock times. |
| Sink | in | Absorbs items, records end-to-end latency; can keep items for inspection. |
| Server | in, out, failed | `capacity` parallel servers or a shared resource; `service_time` or `item.work / speed`; priority, preemption (resume or restart); `failure` probability or expression, failed items leave by `failed` (or `out` when unconnected). |
| ProcessorSharingServer | in, out | A bus, link or shared CPU: `rate` divided among items in service, work from `item.work` or `item.size`. |
| Delay | in, out | Delays every item independently (propagation, pickup latency). |
| Queue | in, out | Explicit buffer with its own capacity and discipline. |
| Batch / Unbatch | in, out | Collect N items (or a timeout) into one batch item and release them again. |
| Poller | in, out | A cron job, sync timer or polling loop: releases what is waiting only at periodic ticks (fixed schedule, per-tick overhead), one by one or as a batch; optional `uptime`/`downtime` for a machine that is sometimes off. |
| FanOut | in, N outs | round_robin, random, weighted, least_loaded, broadcast, by_attr, rules (expressions). |
| Merge | N ins, out | Forwards several inputs to one output. |
| Split / Join | in, out | Fork an item into children and reassemble when all return. |
| Pipeline | in, done / steps, out | A DAG of steps per job; emits ready steps as items, collects completions, records critical path. |
| ExternalCall | in, out | Calls a real function; its wall-clock time becomes simulated time (real components inside a paced simulation). |
| Composite | mapped | Any internal topology with exposed ports; also definable as a reusable type. |

Fidelity variants: the same type name can have several behavior classes (`fidelity: statistical`
is the default); a spec may carry parameters per fidelity under `models:`.

### Model YAML

```yaml
name: ci
resources:
  runners: {kind: counted, capacity: 4}
components:
  - name: commits
    type: Source
    params: {interarrival: {dist: exponential, mean: 5 min}, kind: job}
  - name: build
    type: Server
    params: {resource: runners, service_time: {dist: lognormal, mean: 8 min, std: 3 min}}
  - name: link
    spec: network/1gbe-link          # from the spec library, parameters may be overridden
    params: {rate: 100 MB/s}
  - name: done
    type: Sink
connections:
  - {from: commits, to: build, queue: {capacity: 50, discipline: priority}}
  - {from: build, to: link}
  - {from: link, to: done}
```

Every quantity carries units (`5 ms`, `100 MB/s`, `4 KiB`, `3 items/min`); mismatches are
rejected. Parameters may be constants, distributions, or expressions such as
`{expr: "item.size / params.bandwidth + params.latency"}`, including conditional forms and
sampling functions (`normal(...)`, `lognormal(...)`).

## Python API

```python
from proxim.model import Model
from proxim.components.basic import Source, Server, Sink
from proxim.experiments import RunConfig, Scenario, run_experiment
from proxim.analysis import bottlenecks, sensitivity, report

m = Model("mm1")
m.add(Source("a", interarrival={"dist": "exponential", "mean": 1.25}, kind="req"))
m.add(Server("s", service_time={"dist": "exponential", "mean": 1.0}))
m.add(Sink("z"))
m.connect("a", "s"); m.connect("s", "z")

r = m.run(duration="2 h", seed=1, warmup="10 min")
print(r.items["req"]["latency"]["p95"], r.components["s"]["utilization"])
print(report(r))

exp = run_experiment(m, [Scenario("base"), Scenario("two", {"s.capacity": 2})], replications=5,
                     config=RunConfig(duration="2 h", warmup="10 min"))
print(exp.compare("base", "two", "items.req.latency.mean"))   # paired difference with CI and p-value
```

Modules: `proxim.model`, `proxim.components.*`, `proxim.distributions`, `proxim.units`,
`proxim.expr`, `proxim.engine` (the only place SimPy is imported), `proxim.specs`,
`proxim.importers`, `proxim.experiments`, `proxim.analysis`, `proxim.optimize`,
`proxim.validation`, `proxim.mcp_server`, `proxim.cli`.

## MCP server for agents

```bash
uv run proxim-mcp            # stdio; or: uv run proxim mcp -- --max-duration 1e7
```

Claude Code: `claude mcp add proxim -- uv --directory /path/to/proxim run proxim-mcp`.

Tools (36): `list_component_types`, `list_specs`, `get_spec`, `create_spec`, `create_model`,
`import_model`, `export_model`, `describe_model`, `add_component`, `remove_component`,
`add_resource`, `connect`, `set_parameter`, `validate_model`, `run`, `get_results`,
`get_metric`, `list_metrics`, `analyze_bottlenecks`, `critical_path`, `explain`,
`run_experiment`, `compare_scenarios`, `sweep`, `sensitivity`, `optimize`,
`import_measurements`, `propose_specs`, `validate_against_measurements`, `calibrate`,
`record_prediction`, `check_prediction`, `list_predictions`, `save_session`, `load_session`,
`status`. Every call is bounded (simulated duration, events, replications, trials, wall time)
so an agent cannot start an unbounded run. Results are referenced by id and sessions can be
saved and reloaded.

## Spec library

Built-in specs live in `proxim/library/data/` and user specs in `~/.proxim/library`
(override with `PROXIM_LIBRARY`). Each spec records its type, parameters (optionally per
fidelity), tags, and provenance: `datasheet` with a URL, `measurement` with a measurement id,
or `estimate` with notes. Specs can `extends` one another.

Starter set: `ci/` (hosted runner sizes, self-hosted runner, dispatch delay, artifact storage,
step archetypes), `storage/` (HDD, SATA and NVMe SSDs, SATA, PCIe, USB-C and UART links),
`network/` (1 GbE and 10 GbE links, switch, WAN delay). The CI values are labelled estimates:
calibrate them with your own data.

## Importers

| Kind | Source | Produces |
|---|---|---|
| csv | columns like component, start, end or duration, wait, size | durations and waits per component |
| github_actions | `{"jobs": [...]}` from the API, or `owner/repo` to fetch live | job and step durations, queue waits, runner labels |
| gitlab_ci | `GET /projects/:id/jobs` JSON | job durations, queued_duration, stage, runner |
| fio | `fio --output-format=json` | latency distribution per job and direction, IOPS, bandwidth, queue depth |
| iperf3 | `iperf3 --json` | link goodput |
| ping | ping text | round-trip time samples |

`propose_specs` fits the standard families to each component's samples (AIC-ranked, with
Kolmogorov-Smirnov statistics), falls back to an empirical distribution when nothing fits,
and emits specs with measurement provenance plus a fit report.

The GitHub Actions importer normalizes step names across action versions
(`Run actions/checkout@<sha>` becomes `actions/checkout`), records the gaps between
runs as an arrival process (`triggers`), and `propose` turns a job's queue wait into a
`Delay` spec (`<prefix>/<job>-wait`) and the arrival process into a `Source` spec.
Spec names are slugs of the measured names; the original name stays in the description.
When arrival records carry instants, `propose` also derives the 24-hour profile
(`--tz-offset -5` for local hours) so the Source reproduces the day/night pattern.
When no parametric family fits (the GitHub API reports whole seconds, so this is
common), the spec carries the measured samples as an empirical distribution.

## Validation loop

`compare_to_measurements` reports per-metric error between a run and a measurement run.
`calibrate` adjusts chosen parameters within bounds to minimize that error. `record_prediction`
stores what the model predicts before you change the real system; `check_prediction` compares
it with measurements taken afterwards. Predictions and experiments persist in SQLite.

## Design notes

- Deterministic: same model and seeds give identical results bit for bit (golden test).
  Each component draws from its own random stream, so changing one component never perturbs
  another, which gives common random numbers across scenarios.
- Fast enough: about 345k events per second with 200 components on a laptop, so ten
  million events take under a minute.
- Virtual time by default; `--realtime-factor` paces the clock to wall time so real
  components (`ExternalCall`) can be mixed in.
- SimPy is confined to `proxim/engine`; a different backend can be added behind the same
  component API.

## License

MIT.
