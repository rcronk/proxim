# proxim Requirements

Status: v1.0 implemented 2026-12-21; v1.1 (software-in-the-loop, section 5.12) and v1.2
(visualization, section 5.13) 2026-12-22.
Every Must is implemented and traced to a test (tests/test_golden.py enforces this).
The status of every requirement is in section 10.

## 1. Vision

proxim is a process and system simulator with an AI agent as a first-class user.
A person or an agent describes a real system (a CI/CD pipeline, a storage stack, a
network, an assembly line) as a graph of components. Each component's behavior is
parameterized from a spec sheet or from measurements taken on the real thing. The
simulator runs the system in virtual time, reports statistics, ranks bottlenecks,
and supports controlled experiments. An agent uses it to find optimizations
safely, applies them to the real system, measures again, and closes the loop.

The core loop the tool must support end to end:

    observe real system -> import measurements -> build calibrated model
    -> validate model against reality -> experiment / optimize in simulation
    -> recommend changes with expected gain and uncertainty
    -> apply to real system -> measure -> compare predicted vs actual -> recalibrate

A second loop, for a system that is hard to test end to end, puts real code inside the
simulation instead of a model beside it (software-in-the-loop, section 5.12):

    model the whole system -> swap one component for the developer's real code
    (Python, an executable, a service) -> run it against the simulated rest
    -> compare the stub with the real code -> change the code, rerun, tune
    -> record what the real code did -> refit the stub from it

## 2. Goals and non-goals

Goals
- Cross-domain component model: a disk, a bus, a build runner, and a human
  packing station are the same kind of object (ports, behavior, parameters).
- Spec-driven and measurement-driven parameterization with provenance.
- Deterministic, seedable, fast virtual-time simulation; optional wall-clock pacing.
- Statistically sound experiments: replications, confidence intervals, comparisons.
- Bottleneck and sensitivity analysis as built-in outputs.
- An MCP server so any agent can build, run, analyze, and optimize without code.
- A versioned library of reusable component specs.

Non-goals (v1)
- Protocol- or cycle-accurate hardware simulation (MQSim, gem5, ns-3 own that).
- A GUI. Visualization is charts and reports, not an editor.
- Continuous-time physics (Modelica territory). Fluid-flow approximations are fine.
- Replacing the discrete-event engine. proxim builds on SimPy; a Rust backend
  (NeXosim) is a later option gated on measured need.

## 3. Users

- Engineer: writes Python or YAML, runs from the CLI, reads reports.
- AI agent: drives everything through MCP tools; never needs to write Python.
  Every capability available in Python must be reachable through MCP with
  structured (JSON) inputs and outputs.
- Developer (or an agent writing code): tunes one real piece of code inside a
  simulated system, the rest of which is stubbed by the model (section 5.12).

## 4. Core concepts

- Component: a unit of behavior with named input and output ports, parameters,
  state, and collected metrics. Atomic or composite.
- Composite: a component whose behavior is an internal topology of components,
  with some internal ports exposed as its own.
- Port: typed endpoint. Connections join an output port to an input port, with
  an optional queue (capacity, discipline).
- Item: the thing that flows (a job, an I/O request, a packet, a box). Carries
  attributes (size, priority, creation time, path history).
- Resource: a shared capacity constraint a component acquires during work.
- Spec: a data file giving a component's parameters, each a constant or a
  distribution, with units and provenance.
- Model: a topology of components plus workload sources. Serializable to YAML.
- Scenario: a model plus a set of parameter overrides.
- Experiment: one or more scenarios, each run as N seeded replications.
- Distribution: a sampling rule. May be conditional on item or component state.

## 5. Functional requirements

IDs are stable for test traceability. "Must" is v1; "Should" is v1 if cheap,
else v2; "May" is later.

### 5.1 Engine (ENG)

- ENG-1 Must run on a virtual clock using a discrete-event core (SimPy).
- ENG-2 Must be deterministic: same model, same seeds, same output, bit for bit.
- ENG-3 Must support a wall-clock pacing mode with a configurable speed factor
  (1.0 = real time, 0 = as fast as possible).
- ENG-4 Must stop on any of: simulated duration, item count completed, wall
  time, or a user predicate.
- ENG-5 Must support a warm-up period excluded from statistics.
- ENG-6 Must expose a stepping API (advance to next event, advance to time t)
  for interactive and agent use.
- ENG-7 Should allow an external adapter component whose behavior is a real
  system call (HTTP, subprocess) used under pacing mode. Full
  hardware-in-the-loop is a May.
- ENG-8 Must run hundreds of components and 10M events in minutes on a laptop.
- ENG-9 Must emit a structured event log (JSON lines) with per-event time,
  component, item, and kind, filterable by level.

### 5.2 Components and topology (CMP)

- CMP-1 Must define atomic components as Python classes with declared ports,
  parameters (with units and defaults), and a behavior coroutine.
- CMP-2 Must support composite components built from an internal topology,
  nestable to any depth, with exposed ports.
- CMP-3 Must support fidelity levels: a spec may ship several behavior models
  for the same component type (e.g. `statistical`, `detailed`) sharing one
  port interface; the model selects which to use per component.
- CMP-4 Must support connections with queues: unbounded or bounded capacity,
  FIFO, LIFO, priority, and random disciplines; blocking or drop on full.
- CMP-5 Must provide routing components: fan-out (broadcast, round-robin,
  random, weighted, least-loaded), fan-in (merge), conditional routing on
  item attributes, split and join (fork a job into parallel sub-items and
  rejoin when all complete).
- CMP-6 Must provide a DAG workload component: an item carries a dependency
  graph of steps, each step dispatched to a component when its predecessors
  finish. This is the CI/CD pipeline primitive.
- CMP-7 Must provide base component types: Source (arrival process), Sink,
  Server (delay with resource use), Queue, Batch, Delay, Router variants,
  Resource types in 5.3.
- CMP-8 Must serialize any model to and from YAML with no information loss.
- CMP-10 Should (added 2026-12-24): a Server's own servers break down and are repaired
  (`uptime`, `downtime`; by clock or by working time; each alone or all together; the job in
  service resumes or restarts).
- CMP-12 Should (added 2026-12-24): items give up waiting: a Server's `patience`, an arrival
  turning away from a queue that is too long (`balk_at`), and the queue cleared when the last
  server goes off duty (`at_closing: clear`); they leave by `left`.
- CMP-11 Should (added 2026-12-24): a Server's own servers keep a weekly calendar of shifts,
  with a number on duty per shift; the job in hand at the end of a shift is finished or paused.
- CMP-13 Should (added 2026-12-26): an item takes a unit of a shared resource at one component and
  keeps it through those that follow until it gives it back (`Seize`, `Release`): a worker slot
  held while the job uses other resources in turn. A Sink gives back what an item still holds.
- CMP-14 Should (added 2026-12-26): a Server or Delay writes item attributes when it is done
  (`set`: constants, distributions or expressions over the item), so a job can count its rounds
  and a rule can send it round again or out.
- CMP-15 Should (added 2026-12-26): a model has levels, amounts that components add to (`add`) and
  expressions read (`levels.<name>`): how much is stored, how much of an allowance is used. A
  service time can depend on one, and each is reported (final, mean, max) and is a metric.
- CMP-16 Should (added 2026-12-26): a level may go back to its start every period (`reset_every`),
  so expressions and rules read this period's amount, and the run reports what was added in each
  period.
- CMP-17 Should (added 2026-12-26): an item waits until a level holds the amount it needs, and takes
  it (`Take`): stock, the tokens of a rate limit, a quota that comes back each period.
- CMP-18 Should (added 2026-12-26): a level keeps itself stocked (`reorder`): when it and what is on
  its way are at or below a figure, more is ordered and arrives after a lead time.
- CMP-19 Should (added 2026-12-27): a level has some taken away when it runs high (`collect`):
  when it, less what is already to go, is at or above a figure, a collection comes after a lead
  time and takes an amount or leaves a figure. A level may have both this and `reorder`.
- CMP-20 Should (added 2026-12-27): a server shared between groups of items serves one group at a
  time (`TurnServer`): it stays with a group while that group has work, loses a `switch_time` at
  each change, and passes the turn at a limit on another group's wait, on the turn's length or on
  the items served in it.
- CMP-9 Must validate a model before running: unconnected required ports,
  unit mismatches, unknown parameters, cycles where disallowed.

### 5.3 Resources (RES)

- RES-1 Must: exclusive resource (one holder).
- RES-2 Must: counted resource (N slots).
- RES-3 Must: processor-sharing resource. Capacity is divided among current
  users; a user's work rate changes when others join or leave. Used for
  buses, links, shared CPUs.
- RES-4 Must: priority queues on every resource; preemption as an option
  (preempt-resume and preempt-restart).
- RES-5 Must record utilization, queue length, and wait time per resource.

### 5.4 Distributions and randomness (DST)

- DST-1 Must support: constant, uniform, normal (optionally truncated),
  lognormal, exponential, gamma, Weibull, triangular, Erlang, discrete
  choice with weights, and empirical (histogram or raw sample set).
- DST-2 Must support conditional distributions: a parameter expressed as a
  function of item attributes or component state (e.g. transfer time =
  size / bandwidth + latency; latency as a function of queue depth).
  Expressed as a small safe expression language in YAML, or Python callables.
- DST-3 Must support fitting an empirical sample to the standard families and
  reporting goodness of fit, so imported data can become a named
  distribution with parameters.
- DST-4 Must use independent seeded random streams per component so changing
  one component does not perturb another's samples (common random numbers).
- DST-5 Must carry units on every quantity (seconds, bytes, items) and
  convert or reject mismatches.

### 5.5 Specs and component library (LIB)

- LIB-1 Must define a spec file schema (YAML, JSON Schema validated) with:
  component type, behavior model per fidelity, parameters as values or
  distributions, units, and provenance.
- LIB-2 Provenance must record source type (`datasheet`, `measurement`,
  `estimate`), a URL or measurement run ID, date, and author.
- LIB-3 Must ship a starter library covering the first vertical: CI runner
  types (hosted sizes, self-hosted), job step archetypes (checkout, cache
  restore, build, test, upload artifact, deploy), queue/dispatch behavior,
  and artifact storage. Storage (HDD, SATA/NVMe SSD, SATA/NVMe bus) and
  network (link, switch) specs are Should.
- LIB-4 Must let a user or agent add a spec at runtime from parameters or
  from imported measurements, and save it to the library.
- LIB-5 Should support spec inheritance (a specific SSD model extends a
  generic NVMe SSD).

### 5.6 Characterization importers (IMP)

Each importer produces a measurement run (raw samples with metadata) and a
proposed spec via DST-3.

- IMP-1 Must: GitHub Actions and GitLab CI job APIs. Pull per-job and per-step
  durations, queue wait, runner label, concurrency, outcome. Also accept an
  exported JSON file so no network is needed in tests.
- IMP-2 Must: generic CSV of (component, start, end[, size][, attributes]).
- IMP-3 Should: fio JSON output (latency percentiles and histograms, IOPS,
  bandwidth per queue depth and block size) and blktrace.
- IMP-4 Should: iperf3 JSON and ping output for link bandwidth and latency.
- IMP-5 Must report the fit: sample count, chosen family, parameters, and
  goodness of fit, and keep the raw samples for empirical use.

### 5.7 Experiments and statistics (EXP)

- EXP-1 Must run a scenario as N replications with distinct seeds and report
  mean, standard deviation, and confidence intervals per metric.
- EXP-2 Must run parameter sweeps (grid and list) producing a results table.
- EXP-3 Must compare scenarios with paired statistics using common random
  numbers, reporting the difference with a confidence interval.
- EXP-4 Must include a built-in optimizer over declared parameter ranges with
  a user-chosen objective. v1: random search and Bayesian optimization
  (via an existing library). Objectives may be any reported metric or a
  weighted combination with constraints.
- EXP-5 Must run replications in parallel across processes.
- EXP-9 Should (added 2026-12-25): say what to change from the model's costs and one metric of
  benefit, with no objective chosen beforehand: the change that does better and costs no more;
  the cheapest step to each next level of benefit with its price per item; and, where the
  benefit is priced, the best net checked at both ends of every amount that states a range,
  naming the amount and the trade when the answer depends on one.
- EXP-6 Must persist experiment results (parquet or SQLite) with the full
  model and seeds so any result is reproducible.

### 5.8 Analysis and reporting (ANA)

- ANA-1 Must report per component: utilization, queue length over time,
  wait time distribution, throughput, items dropped or blocked.
- ANA-2 Must report end to end per item class: latency p50/p90/p95/p99,
  throughput, work in progress over time.
- ANA-3 Must rank bottlenecks by utilization and by sensitivity: for each
  component, the change in the objective metric when it is made X% faster
  or given one more unit of capacity, computed by automatic experiments.
- ANA-4 Must compute critical path for DAG items: which step chain
  determined total time, aggregated across items.
- ANA-5 Must produce a machine-readable report (JSON) and a human one
  (Markdown with charts as PNG or HTML).
- ANA-6 Should flag unstable systems (arrival rate exceeding service
  capacity, queues growing without bound).
- ANA-7 Should (added 2026-12-24): price a run from a `costs` section of the model: per
  server-hour provided, per server-hour busy and per item for components and resources; a
  value per completed item and a holding cost per item-hour for item kinds. Cost figures are
  metrics like any other.
- ANA-8 Should (added 2026-12-26): price an allowance: an amount of a level included in each
  period, with what is added beyond it paid for by the unit (`costs.allowances`). A period
  covered in part has its share of the included amount. A Pipeline's billed units can fill the
  level (`bill_to`).
- ANA-9 Should (added 2026-12-26): price keeping an amount: each unit of a level for each hour it
  is there (`costs.levels.<name>.per_unit_hour`).

### 5.9 Validation loop (VAL)

- VAL-1 Must compare a model's predicted metrics against a measurement run of
  the real system and report the error per metric.
- VAL-2 Must support calibration: adjust chosen parameters within bounds to
  minimize that error, using the optimizer from EXP-4.
- VAL-3 Must record predictions made before a real-world change and, after a
  new measurement is imported, report predicted versus actual.
- VAL-4 Should track calibration history per spec so drift is visible.

### 5.10 MCP server (MCP)

- MCP-1 Must expose, at minimum: list_component_types, list_specs, get_spec,
  create_spec, import_measurements, create_model, add_component,
  connect, set_parameter, validate_model, run, run_experiment, optimize,
  get_results, compare_scenarios, analyze_bottlenecks, critical_path,
  validate_against_measurements, explain (natural-language-ready summary
  of a result with the numbers behind it).
- MCP-2 All inputs and outputs must be JSON Schema documented. Errors must be
  actionable (what was wrong, what is allowed).
- MCP-3 Must be stateful across a session (models and results referenced by
  ID) and able to save and load sessions.
- MCP-4 Must enforce bounds so an agent cannot start an unbounded run:
  configurable limits on simulated time, events, replications, wall time.
- MCP-5 Should also be exposed as a CLI with identical JSON in and out.

### 5.11 Python API and CLI (API)

- API-1 Must offer a Python API that is the single implementation; MCP and CLI
  are thin layers over it.
- API-2 Must offer a CLI: validate, run, experiment, import, report.

### 5.12 Software-in-the-loop (SIL)

Added 2026-12-22 after the use case was stated in full: an agent or developer
simulates a complex system that cannot be tested closely enough, then swaps one
simulated piece for the code under development and tunes that code against the
simulated rest. This refines ENG-7, which only named an "external adapter".

- SIL-1 Must let a real implementation stand in for any component without
  writing proxim code: a Python callable (Python API), an importable
  `module:function`, a subprocess speaking one JSON request and one JSON
  response per line (or one process per item), or an HTTP endpoint. All four
  are declarable in YAML and reachable from the CLI and MCP.
- SIL-2 Must give the real code the inputs the modelled component would see
  (component name, simulated time, item id, kind, size, attributes, path) and
  carry its outputs back the same way: attributes merged into the item, output
  port chosen (`failed` counts as a failure like a Server's), item dropped, or
  a result stored on the item.
- SIL-3 Must decouple simulated service time from the real call: the code may
  report a `duration` (so a stub-fast implementation can model slow work and
  the run stays faster than real time), or its wall-clock time is used
  (divided by the pacing factor under wall-clock pacing), or the model's own
  distribution is used so only the code's decisions are real.
- SIL-4 Must make the swap an ordinary override (`<component>: {command|url|python: ...}`
  or `{type: ..., params: ...}`), keeping the component's name and connections,
  so a swapped model works in scenarios, experiments, sensitivity and the MCP
  tools unchanged.
- SIL-5 Must compare the stub with the real code on the same seeds: the
  component's own statistics under both with the stub's relative error, and
  paired system-level differences (`proxim swap-compare`, MCP `compare_swap`).
- SIL-6 Must record every real call (start, end, duration, wall time) in the
  measurement CSV format so the stub can be recalibrated from the real code
  with the existing importer and `calibrate` (VAL-2).
- SIL-7 Should stop the run on an error or timeout in the real code with the
  item that triggered it, or on request route such items to `failed`.
- SIL-8 May: hardware-in-the-loop (a device on a serial or USB link standing
  in for a component) under wall-clock pacing. Done 2026-12-27: `device:` writes a line per
  item to a serial port and reads one back; `overlap: true` makes real calls side by side in
  real time under pacing, so a device's own behaviour under several requests is in the run.

### 5.13 Visualization (VIS)

Added 2026-12-22. A diagram teaches someone how the system works, lets the
author check that the model is the system they meant, and shows where it backs
up; an animation shows the flow and the pile-ups happening.

- VIS-1 Must draw any model as a layered left-to-right diagram (SVG, plus a
  Graphviz DOT export): a box per component with a type icon, its connections
  with port names where they are not the defaults, composites as groups, and
  feedback connections distinguishable from forward flow.
- VIS-2 Must, given a run's results, color components by utilization, badge the
  busiest, weight edges by flow, label them with queue lengths, and show each
  component's utilization and wait on the box.
- VIS-3 Must carry callouts: warnings and stability flags from the run, the
  busiest component's evidence, real-code components, end-to-end latencies,
  and in the static picture the spec a component came from, arrival profiles
  and modelled outages; each shown parameter carries a sketch of its
  distribution's shape (constant, uniform, normal, lognormal, exponential,
  empirical, ...).
- VIS-4 Must give each item kind its own icon and colour, on the sources that
  make it and the sinks that complete it, with a legend.
- VIS-5 Should replay a run as an animation (self-contained HTML): items move
  along the edges as tokens, wait in front of the component they are queued
  for, nodes darken with items in service; play, pause, speed and a time
  scrubber; a time window and a row cap for large runs.
- VIS-6 Must be reachable from the CLI (`proxim diagram`, with `--swap` and
  `--override` like `run`) and from MCP (`diagram`, `animate`), and accept a
  results JSON saved by `proxim run --save`.
- VIS-7 May: PNG through cairosvg (`proxim[png]`); a wrapped layout for very
  long chains; a live view of a paced run: the diagram served on a local port
  with items moving as the engine logs events (server-sent events), paced by
  `speed` simulated seconds per wall second, starting when the first viewer
  connects (or at once), joinable late from the items then in flight, stoppable
  from the page, showing the summary and the coloured diagram when the run
  ends; from the CLI (`proxim live`, with `--swap` so real code can be watched
  inside the simulated system), Python (`proxim.live`) and MCP (`live`,
  `live_status`, `stop_live`).
- VIS-8 Should export the same picture as text for tools people already use
  or can embed: Mermaid (`flowchart LR`, for Markdown, GitHub, Notion, Obsidian),
  D2, Excalidraw JSON and draw.io XML, carrying the same names, parameter
  lines, utilization colours, bottleneck marks, resources, feedback edges and
  numbered notes as the SVG; Excalidraw and draw.io take our layout positions,
  D2 lays out itself. The animation Should also be exportable as an SVG
  animated by SMIL (no script) so it plays wherever SVG embeds: items appear,
  wait, sit in service and vanish over a chosen replay length with a progress
  bar; counters and the scrubber stay HTML-only. Reachable from the CLI by
  `--format` or output extension and from MCP `diagram`/`animate(format=)`.
  The D2 text Should carry its layout engine and sketch choice in D2's own
  config block, and Should be renderable to D2's SVG through a D2 engine the
  user has installed (binary or the JavaScript package), from CLI and MCP.

## 6. Non-functional requirements

- NFR-1 Python 3.12+. Dependencies: simpy, numpy, scipy, pydantic, pyyaml,
  an MCP SDK, an optimization library. Keep the core light; importers and
  charts as optional extras.
- NFR-2 Test-driven: every requirement ID maps to at least one test. Unit
  tests for components use the stepping API with fixed seeds. Statistical
  tests assert on confidence intervals, not point values.
- NFR-3 Determinism verified by a golden test: fixed model and seed produce a
  known digest of the event log.
- NFR-4 Performance budget tracked by a benchmark model in CI; regressions
  over 20% fail.
- NFR-5 License MIT.
- NFR-6 Engine isolation: nothing outside the engine package imports SimPy
  directly, so a second backend can be added.
- NFR-7 The existing thread-based prototype is replaced, not extended.

## 7. Roadmap

- v0.1 Engine, atomic components, Source/Server/Sink/Queue, standard
  distributions, counted and exclusive resources, YAML model, CLI run,
  JSON report. Golden determinism test.
- v0.2 Composite components, routing, split/join, DAG workload, processor
  sharing and preemption, conditional distributions, units.
- v0.3 Spec schema and starter CI/CD library, CSV and GitHub Actions
  importers, distribution fitting.
- v0.4 Experiments: replications, sweeps, paired comparison, parallel runs,
  persistence. Bottleneck ranking and sensitivity, critical path.
- v0.5 MCP server over the full API, session persistence, run bounds.
- v0.6 Optimizer, calibration, validation loop with predicted-vs-actual.
- v0.7 Storage and network specs and importers (fio, blktrace, iperf),
  wall-clock pacing, external adapter component.
- v1.1 (2026-12-22) Software-in-the-loop: real code swapped in for a component,
  stub-vs-real comparison, recalibration from recorded real calls (SIL-1..7).
- v1.2 (2026-12-22) Diagrams colored by a run, callouts, item and distribution
  icons, DOT export, HTML animation of the event log (VIS-1..6).
- v1.3 (2026-12-22) Text exports (Mermaid, D2, Excalidraw, draw.io), SMIL SVG
  animation, D2 rendering through an installed engine (VIS-8); live view of a
  paced run (VIS-7).
- v1.4 (2026-12-22) blktrace importer (IMP-3 complete).
- Later: NeXosim backend, GUI. (Hardware-in-the-loop, SIL-8, was done on 2026-12-27.)

## 8. Open questions

The four questions this section opened with are settled (2026-12-21, in the code):

- Expression language: a restricted Python subset checked with an `ast` whitelist
  (`proxim/expr.py`).
- Result storage: SQLite (`ResultsStore`). No parquet export has been asked for.
- Optimizer: Optuna's TPE sampler behind the `optimize` extra; grid and random search need
  nothing extra.
- Name: `proxim`.

Open now:

- The live view's motion has been checked in screenshots only. The replay was watched by the
  user on a phone on 2026-12-22 (the CI pipeline over 8 h, sent as a file): it rendered, and
  tokens flowed between the nodes. Smoothness and speed were not remarked on. The live page
  draws with the same code. Its pacing was measured on 2026-12-23 in headless Chrome, with a
  sampler added to the page through a proxy (no person watched): the CI pipeline at 10
  simulated minutes a second and the packing line in real time. The page's clock ran at
  0.9993 to 1.0005 of the intended rate, never backwards, at 60 frames a second with no gap
  over 36 ms, with up to 23 tokens on screen. One flaw: the clock ran up to 0.2 s behind and
  jumped at each event, because the server sent the time of the last event while the engine
  slept towards the next. The server now sends the paced position (`LiveServer._now`, with a
  test); measured again, the clock stays within 20 ms and its largest step is 1.04 of an
  even one. Token motion closed a quarter of the distance per frame, so it was twice as fast
  on a 120 Hz screen; it now goes by elapsed time. The live page was watched by the user on 2026-12-26 and seemed fine.
  The replay page was measured the same way (CI pipeline over 8 h, 6785 events, the whole span
  in 13 s and in 3 s): 60 frames a second, no gap over 19 ms, the clock within 0.5% of the
  speed the slider shows. Nothing to change there.

Closed 2026-12-22 (decided without the user, who was away; confirmed by the user the same day
with one change: also fit a slowdown that levels off):

- Device parallelism from a trace. `propose --sweep` (library `propose_load_curve`, MCP
  `sweep_measurement_ids`) takes captures of one device at three or more queue depths and
  proposes one Server: capacity is the deepest depth captured, the service time is the
  shallowest capture's distribution, and `load_factor` is `1 + slope x max(0, state.busy -
  knee)` fitted to the mean time in the device against the mean number in flight. No
  simulation is run for the fit. On the real sweep, fitted on depths 1, 4, 16 and 64 (slope
  0.04, knee 5.3, worst fit -5.7% at depth 4), a closed loop built from the spec gave depths
  2, 8 and 32 within 6.8% on IOPS and 8.1% on time in the device. The form is one straight
  line past a knee because that is what this disk showed. With five depths or more a second
  form, `1 + rise x (1 - exp(-max(0, state.busy - knee) / scale))`, is fitted too; each form
  predicts every capture from the others, and the levelling form is used only when its error
  there is under 0.8 of the line's (it has one more parameter to earn). Both errors are in the
  answer (`load_curve.forms`). On the real sweep at all seven depths the line predicts a
  left-out depth within 6.4% on average and the levelling form within 12.1%, so the line stays.
## 10. Implementation status

Where it stands (2026-12-27, audited by requirement): of the 92 functional requirements all are
done (SIL-8, hardware-in-the-loop, and CMP-20 on 2026-12-27). Of the seven
non-functional ones six are met and one is partly met (NFR-4). The NeXosim backend and a GUI
are "Later" and not started. The table below names, for each requirement, tests that show it;
`tests/test_requirements_audit.py` fails when a requirement has no row or a row names a test
that is not there.

What the audit found and did:

- Three things were built and had no test: the report's PNG charts (ANA-5), PNG diagrams and
  the wrapped layout for long chains (both VIS-7). Each has a test now and each passed as built.
- NFR-2 was held by a loose check (the id, or a range holding it, mentioned in any test file).
  It is now held by the table.
- NFR-4 is partly met: see its row. A workflow that runs the suite on each push would close
  it; that spends hosted minutes on an account whose minutes ran out on 2026-12-23, so it is
  the user's to decide.
- IMP-1: there is no fetch from GitLab's API, only its saved JSON; the fetch from GitHub's
  has no test.
- MCP-2: inputs carry a schema; outputs are described in words.

Open and known, none of them a requirement of sections 5 and 6:

- Diagrams do not show a job replaced by a newer one (`supersede_by`) or a step's `chance`.
- A measured figure carries a range only for sample statistics (mean and percentiles).
- From round 13: a blank csv duration still counts as a record; `--watch =lower` gives the
  unknown-metric message; a quiet last block of a replay list cannot be expressed.
- A plain queue costs about 21 us an item.
- Three predictions wait on real data, all checked by the home-projects session: the
  30-minute hold (week ending 2027-01-01), the droplet sync at one minute, and January's
  billed CI minutes against 1,795.

The systems modelled so far: the home-projects loop (calibrated, costed, advice handed over
and partly deployed), its CI (billed minutes against the plan), a saturated disk (held-out
depths within 6% IOPS), proxim's own test suite (the answer applied), and the public CI of
CPython and uv.

### Audit by requirement (2026-12-26)

| ID | Level | Status | Tests | Note |
|---|---|---|---|---|
| ENG-1 | Must | Done | `tests/test_engine.py::test_virtual_clock_advances_without_wall_time` |  |
| ENG-2 | Must | Done | `tests/test_engine.py::test_two_engines_same_seed_produce_identical_logs`; `tests/test_golden.py::test_golden_event_log_digest_is_stable` |  |
| ENG-3 | Must | Done | `tests/test_engine.py::test_pacing_mode_slows_to_wall_clock` |  |
| ENG-4 | Must | Done | `tests/test_engine.py::test_stop_on_item_count`; `tests/test_engine.py::test_stop_on_predicate`; `tests/test_engine.py::test_stop_on_wall_time`; `tests/test_engine.py::test_stop_on_max_events_bound` |  |
| ENG-5 | Must | Done | `tests/test_engine.py::test_warmup_triggers_reset_callbacks`; `tests/test_engine.py::test_in_warmup_flag` |  |
| ENG-6 | Must | Done | `tests/test_engine.py::test_step_and_run_until` |  |
| ENG-7 | Should | Done | `tests/test_components.py::test_external_call_component_measures_wall_time`; `tests/test_sil.py::test_sil1_http_endpoint` | Superseded by SIL-1..7. |
| ENG-8 | Must | Done | `tests/test_golden.py::test_performance_budget_hundreds_of_components` | 200 components at 100k events/s or more. The 10M-event figure rests on a measurement (2.95M events in 15.2 s, 2026-12-22), not on a test. |
| ENG-9 | Must | Done | `tests/test_engine.py::test_event_log_records_structured_events`; `tests/test_engine.py::test_event_log_filters_by_level` |  |
| CMP-1 | Must | Done | `tests/test_components.py::test_custom_component_class_via_registry`; `tests/test_components.py::test_unknown_param_and_unit_mismatch_rejected` |  |
| CMP-2 | Must | Done | `tests/test_model.py::test_composite_component_with_exposed_ports`; `tests/test_model.py::test_nested_composites_and_parameter_references` |  |
| CMP-3 | Must | Done | `tests/test_model.py::test_fidelity_registry_selects_model_variant`; `tests/test_specs.py::test_spec_fidelity_models` |  |
| CMP-4 | Must | Done | `tests/test_components.py::test_bounded_queue_drops_when_full`; `tests/test_components.py::test_bounded_queue_blocks_upstream`; `tests/test_components.py::test_priority_queue_serves_high_priority_first`; `tests/test_components.py::test_lifo_and_random_disciplines_run` |  |
| CMP-5 | Must | Done | `tests/test_routing.py::test_round_robin_splits_evenly`; `tests/test_routing.py::test_random_and_weighted`; `tests/test_routing.py::test_broadcast_copies_items`; `tests/test_routing.py::test_least_loaded_prefers_shorter_queue`; `tests/test_routing.py::test_merge_component`; `tests/test_routing.py::test_rule_based_routing`; `tests/test_routing.py::test_split_join_waits_for_all_children` |  |
| CMP-6 | Must | Done | `tests/test_pipeline.py::test_pipeline_runs_dag_with_parallelism`; `tests/test_pipeline.py::test_pipeline_records_step_timings_and_critical_path` |  |
| CMP-7 | Must | Done | `tests/test_components.py::test_mm1_matches_queueing_theory`; `tests/test_components.py::test_queue_component_buffers`; `tests/test_components.py::test_batch_and_unbatch`; `tests/test_components.py::test_delay_has_unlimited_concurrency`; `tests/test_poller.py::test_poller_releases_everything_at_the_next_tick` |  |
| CMP-8 | Must | Done | `tests/test_model.py::test_yaml_roundtrip_is_lossless`; `tests/test_pipeline.py::test_pipeline_yaml_roundtrip` |  |
| CMP-13 | Should | Done | `tests/test_seize_set.py::test_cmp13_a_slot_is_held_from_seize_to_release`; `tests/test_seize_set.py::test_cmp13_two_slots_share_the_resource_behind_them`; `tests/test_seize_set.py::test_cmp13_a_sink_gives_back_what_an_item_still_holds` | Asked for by the NOMAD embedding queue: a queue worker's slot held across extraction, embedding and a pause. |
| CMP-14 | Should | Done | `tests/test_seize_set.py::test_cmp14_a_job_goes_round_a_counted_number_of_times`; `tests/test_seize_set.py::test_cmp14_jobs_that_rejoin_the_back_take_turns` | Asked for by the same: a job that does one batch and puts its continuation at the back of the queue. |
| CMP-15 | Should | Done | `tests/test_seize_set.py::test_cmp15_a_level_fills_and_slows_the_work_that_fills_it`; `tests/test_seize_set.py::test_cmp15_a_level_can_start_part_full_and_be_overridden_and_survives_yaml` | Asked for by the same: the vector store slows as it grows past what memory holds. |
| CMP-16 | Should | Done | `tests/test_allowances.py::test_cmp16_a_level_goes_back_to_its_start_every_period`; `tests/test_allowances.py::test_cmp16_a_rule_reads_this_periods_amount_so_work_stops_when_the_allowance_is_used` | The reset is applied when the level is next read or added to, so it adds no events and a model that runs to its end still does. FanOut rules now read `levels` and `now`. |
| CMP-17 | Should | Done | `tests/test_take.py::test_cmp17_an_item_waits_for_stock_and_takes_it`; `tests/test_take.py::test_cmp17_a_quota_that_comes_back_each_period_lets_the_waiting_through`; `tests/test_take.py::test_cmp17_the_amount_is_the_items_own_and_the_first_in_line_is_served_first`; `tests/test_take.py::test_cmp17_reorder_point_and_quantity_by_hand` | First come, first served; an item that can never have its amount stops the run with the reason. |
| CMP-9 | Must | Done | `tests/test_model.py::test_validate_reports_problems`; `tests/test_components.py::test_unknown_param_and_unit_mismatch_rejected`; `tests/test_pipeline.py::test_pipeline_rejects_cyclic_or_unknown_deps` | Cycles are refused among a Pipeline's steps; a loop between components is allowed (retries, closed loops). |
| CMP-10 | Should | Done | `tests/test_availability.py::test_cmp10_a_server_breaks_down_and_is_repaired`; `tests/test_availability.py::test_cmp10_the_job_in_service_resumes_or_restarts`; `tests/test_availability.py::test_cmp10_servers_break_each_on_their_own_or_all_together` |  |
| CMP-11 | Should | Done | `tests/test_availability.py::test_cmp11_a_day_shift_spreads_a_batch_over_the_week`; `tests/test_availability.py::test_cmp11_the_job_in_hand_is_finished_or_paused_at_the_end_of_a_shift`; `tests/test_availability.py::test_cmp11_a_shift_may_staff_fewer_servers` |  |
| CMP-12 | Should | Done | `tests/test_availability.py::test_cmp12_an_item_waits_only_as_long_as_its_patience`; `tests/test_availability.py::test_cmp12_an_item_turns_away_from_a_queue_that_is_too_long`; `tests/test_availability.py::test_cmp12_the_queue_can_be_cleared_at_closing` |  |
| RES-1 | Must | Done | `tests/test_resources.py::test_exclusive_resource_is_capacity_one` |  |
| RES-2 | Must | Done | `tests/test_resources.py::test_shared_counted_resource_between_servers` |  |
| RES-3 | Must | Done | `tests/test_resources.py::test_processor_sharing_splits_capacity`; `tests/test_resources.py::test_processor_sharing_staggered_arrivals` |  |
| RES-4 | Must | Done | `tests/test_resources.py::test_priority_resource_orders_waiters`; `tests/test_resources.py::test_preempt_resume_interrupts_low_priority_work`; `tests/test_resources.py::test_preempt_restart_loses_progress` |  |
| RES-5 | Must | Done | `tests/test_resources.py::test_res_a_server_on_a_shared_resource_reports_the_wait_for_it`; `tests/test_resources.py::test_shared_counted_resource_between_servers` |  |
| DST-1 | Must | Done | `tests/test_distributions.py::test_sample_means_match_parameters`; `tests/test_distributions.py::test_truncated_normal_respects_bounds`; `tests/test_distributions.py::test_from_spec_forms` |  |
| DST-2 | Must | Done | `tests/test_expr.py::test_arithmetic_with_item_attributes`; `tests/test_expr.py::test_disallowed_constructs_rejected`; `tests/test_components.py::test_conditional_service_time_expression` |  |
| DST-3 | Must | Done | `tests/test_distributions.py::test_fit_recovers_family_and_parameters` |  |
| DST-4 | Must | Done | `tests/test_distributions.py::test_random_streams_are_independent_and_deterministic` |  |
| DST-5 | Must | Done | `tests/test_units.py::test_parse_time_units_to_seconds`; `tests/test_units.py::test_to_base_checks_dimension`; `tests/test_components.py::test_unknown_param_and_unit_mismatch_rejected` |  |
| LIB-1 | Must | Done | `tests/test_specs.py::test_spec_validation_and_provenance`; `tests/test_specs.py::test_spec_yaml_roundtrip` | Validated by pydantic models, from which a JSON Schema can be had. |
| LIB-2 | Must | Done | `tests/test_specs.py::test_spec_validation_and_provenance` |  |
| LIB-3 | Must | Done | `tests/test_specs.py::test_library_loads_builtin_specs_for_first_vertical`; `tests/test_importers.py::test_propose_specs_for_storage_and_link` |  |
| LIB-4 | Must | Done | `tests/test_specs.py::test_library_user_dir_add_and_search`; `tests/test_mcp.py::test_model_building_tools` |  |
| LIB-5 | Should | Done | `tests/test_specs.py::test_spec_inheritance` |  |
| IMP-1 | Must | Done | `tests/test_importers.py::test_github_actions_import_from_json`; `tests/test_importers.py::test_gitlab_import_from_json`; `tests/test_fetch_ci.py::test_imp1_github_runs_and_their_jobs_are_fetched`; `tests/test_fetch_ci.py::test_imp1_gitlab_jobs_are_fetched_page_by_page`; `tests/test_fetch_ci.py::test_imp1_without_a_token_gitlab_jobs_come_pipeline_by_pipeline`; `tests/test_fetch_ci.py::test_imp1_a_refusal_is_said_in_words` | Both read the APIs' JSON and both fetch it (2026-12-26: `fetch_gitlab_ci` added, both fetchers tested against a stubbed network, the command line fetches when given a project in place of a file). Tried on gitlab.com: 400 jobs of a public project without a token. Five public servers answered 401 to the list of a project's jobs without a token, so without one the jobs come pipeline by pipeline; child pipelines' jobs are not followed. |
| IMP-2 | Must | Done | `tests/test_importers.py::test_csv_import_durations_and_components`; `tests/test_importers.py::test_csv_import_with_duration_column` |  |
| IMP-3 | Should | Done | `tests/test_importers.py::test_fio_import_builds_latency_distribution`; `tests/test_importers.py::test_imp3_blktrace_pairs_dispatch_and_completion`; `tests/test_importers.py::test_imp3_blktrace_reads_a_capture_from_a_real_device` |  |
| IMP-4 | Should | Done | `tests/test_importers.py::test_iperf_and_ping_imports` |  |
| IMP-5 | Must | Done | `tests/test_importers.py::test_propose_specs_fits_distributions_with_provenance`; `tests/test_importers.py::test_imp5_proposed_spec_reproduces_a_large_sample_with_an_outlier` |  |
| EXP-1 | Must | Done | `tests/test_experiments.py::test_replications_summary_with_confidence_intervals` |  |
| EXP-2 | Must | Done | `tests/test_experiments.py::test_sweep_and_grid_build_scenarios` |  |
| EXP-3 | Must | Done | `tests/test_experiments.py::test_experiment_compare_scenarios_paired`; `tests/test_experiments.py::test_compare_function_rejects_mismatched_seeds` |  |
| EXP-4 | Must | Done | `tests/test_optimize.py::test_random_search_minimizes_latency_with_constraint`; `tests/test_optimize.py::test_optuna_search_if_available`; `tests/test_optimize.py::test_optimizer_objective_can_be_weighted_expression` |  |
| EXP-5 | Must | Done | `tests/test_experiments.py::test_parallel_matches_serial` |  |
| EXP-6 | Must | Done | `tests/test_experiments.py::test_results_store_roundtrip` | SQLite. |
| EXP-9 | Should | Done | `tests/test_advise.py::test_exp9_a_change_that_costs_nothing_is_found_without_a_price_of_the_benefit`; `tests/test_advise.py::test_exp9_a_priced_benefit_gives_one_answer_and_says_when_it_depends_on_a_guess` |  |
| ANA-1 | Must | Done | `tests/test_components.py::test_mm1_matches_queueing_theory`; `tests/test_components.py::test_bounded_queue_drops_when_full`; `tests/test_analysis.py::test_bottlenecks_ranked_by_utilization` |  |
| ANA-2 | Must | Done | `tests/test_components.py::test_mm1_matches_queueing_theory`; `tests/test_components.py::test_wip_series` |  |
| ANA-3 | Must | Done | `tests/test_analysis.py::test_bottlenecks_ranked_by_utilization`; `tests/test_analysis.py::test_sensitivity_identifies_the_bottleneck` |  |
| ANA-4 | Must | Done | `tests/test_analysis.py::test_critical_path_summary_from_pipeline`; `tests/test_pipeline.py::test_pipeline_records_step_timings_and_critical_path` |  |
| ANA-5 | Must | Done | `tests/test_analysis.py::test_markdown_and_json_reports`; `tests/test_requirements_audit.py::test_ana5_charts_are_written_as_png` | The charts had no test until this audit. |
| ANA-6 | Should | Done | `tests/test_analysis.py::test_stability_flags_overloaded_system` |  |
| ANA-7 | Should | Done | `tests/test_costing.py::test_ana7_a_batch_is_priced_from_its_hours_items_and_waiting`; `tests/test_advise.py::test_ana7b_an_amount_carries_its_source_and_range`; `tests/test_advise.py::test_ana7c_value_falls_with_lateness`; `tests/test_billing.py::test_a_short_job_is_billed_a_whole_minute_and_a_long_one_rounds_up` |  |
| ANA-8 | Should | Done | `tests/test_allowances.py::test_ana8_an_allowance_prices_only_what_goes_over_in_each_period`; `tests/test_allowances.py::test_ana8_a_period_covered_in_part_has_its_share_of_what_is_included`; `tests/test_allowances.py::test_ana8_a_pipelines_billed_units_go_to_a_level_and_an_allowance_prices_them`; `tests/test_allowances.py::test_ana8_the_ci_minutes_of_home_projects_as_an_allowance` | Figures worked by hand in the tests. |
| CMP-18 | Should | Done | `tests/test_reorder.py::test_cmp18_a_level_orders_more_when_it_runs_low`; `tests/test_reorder.py::test_cmp18_up_to_brings_the_level_and_what_is_on_its_way_to_a_figure`; `tests/test_reorder.py::test_cmp18_nothing_is_ordered_twice_while_an_order_is_on_its_way`; `tests/test_reorder.py::test_cmp18_a_reorder_rule_is_a_dial` | A fixed order or an order up to a figure; orders are counted and priced (`per_order`, `per_unit_ordered`, `per_unit_lost`). |
| CMP-19 | Should | Done | `tests/test_collect.py::test_cmp19_a_level_has_some_taken_away_when_it_runs_high`; `tests/test_collect.py::test_cmp19_down_to_leaves_a_figure`; `tests/test_collect.py::test_cmp19_a_rack_is_filled_when_low_and_emptied_when_high` | `collect` on a level; priced by the collection and the unit. |
| CMP-20 | Should | Done | `tests/test_turns.py::test_cmp20_it_stays_with_a_group_while_that_group_has_work`; `tests/test_turns.py::test_cmp20_a_waiting_limit_passes_the_turn_once_the_item_in_service_is_done`; `tests/test_turns.py::test_cmp20_a_turn_can_be_limited_in_time_or_in_items`; `tests/test_turns.py::test_cmp20_the_busy_disk_as_a_turn_server_matches_the_real_one_where_it_was_not_fitted` |
| ANA-9 | Should | Done | `tests/test_take.py::test_ana9_keeping_a_level_costs_by_the_unit_hour_and_the_cheapest_order_is_the_textbook_one` | Checked against the economic order quantity: cost an hour within 0.2% of 50/q + q/2 + 1 for seven order sizes, least at 10. |
| VAL-1 | Must | Done | `tests/test_validation.py::test_compare_to_measurements_reports_errors_per_metric` |  |
| VAL-2 | Must | Done | `tests/test_validation.py::test_calibrate_recovers_service_time_scale` |  |
| VAL-3 | Must | Done | `tests/test_validation.py::test_prediction_record_and_check` |  |
| VAL-4 | Should | Done | `tests/test_calibration_history.py::test_calibrations_are_recorded_per_spec_and_drift_is_visible` |  |
| MCP-1 | Must | Done | `tests/test_mcp.py::test_server_lists_all_required_tools`; `tests/test_mcp.py::test_run_and_results_and_explain` |  |
| MCP-2 | Must | Done | `tests/test_mcp.py::test_server_lists_all_required_tools`; `tests/test_agent_mcp_round.py::test_validation_reports_unmatched_and_field_hints` | Each tool has a description and an input schema (from its signature). Outputs are JSON described in the docstrings, with no schema of their own. |
| MCP-3 | Must | Done | `tests/test_mcp.py::test_session_save_and_load` |  |
| MCP-4 | Must | Done | `tests/test_mcp.py::test_limits_are_enforced` |  |
| MCP-5 | Should | Done | `tests/test_cli.py::test_experiment_and_import_and_specs`; `tests/test_golden.py::test_cli_and_mcp_are_thin_layers_over_the_python_api` |  |
| API-1 | Must | Done | `tests/test_golden.py::test_cli_and_mcp_are_thin_layers_over_the_python_api` |  |
| API-2 | Must | Done | `tests/test_cli.py::test_validate_and_run`; `tests/test_cli.py::test_experiment_and_import_and_specs`; `tests/test_cli.py::test_cli_entrypoint_runs` |  |
| SIL-1 | Must | Done | `tests/test_sil.py::test_sil1_subprocess_json_lines_from_yaml`; `tests/test_sil.py::test_sil1_importable_python_function`; `tests/test_sil.py::test_sil1_http_endpoint`; `tests/test_sil.py::test_sil2_python_callable_gets_the_item_and_any_return_is_kept` |  |
| SIL-2 | Must | Done | `tests/test_sil.py::test_sil2_request_and_response_contract`; `tests/test_sil.py::test_sil2_fail_and_drop_route_like_a_server` |  |
| SIL-3 | Must | Done | `tests/test_sil.py::test_sil3_timing_modes`; `tests/test_sil.py::test_sil3_reported_timing_is_deterministic` |  |
| SIL-4 | Must | Done | `tests/test_sil.py::test_sil4_swap_keeps_connections_and_is_an_override`; `tests/test_sil.py::test_sil4_cli_run_swap_and_experiment_scenario` |  |
| SIL-5 | Must | Done | `tests/test_sil.py::test_sil5_swap_comparison_and_report`; `tests/test_sil.py::test_sil5_cli_swap_compare`; `tests/test_sil.py::test_sil5_mcp_swap_component_and_compare_swap` |  |
| SIL-6 | Must | Done | `tests/test_sil.py::test_sil5_record_real_calls_then_compare_the_stub`; `tests/test_sil.py::test_round_record_has_seed_column_and_cli_notes_appends` |  |
| SIL-7 | Should | Done | `tests/test_sil.py::test_sil2_errors_in_the_real_code_are_findings`; `tests/test_sil.py::test_sil3_timeout` |  |
| SIL-8 | May | Done | `tests/test_hardware.py::test_sil8_real_calls_overlap_in_real_time_under_pacing`; `tests/test_hardware.py::test_sil8_a_device_on_a_serial_line_stands_in_for_a_component`; `tests/test_hardware.py::test_sil8_a_shared_resource_still_limits_overlapping_calls` | Hardware-in-the-loop: overlapping real calls under pacing; a serial device (tested against a pseudo-terminal, not a physical port). |
| VIS-1 | Must | Done | `tests/test_diagram.py::test_vis1_svg_has_every_component_and_connection`; `tests/test_diagram.py::test_vis1_layout_is_layered_left_to_right_and_breaks_cycles`; `tests/test_diagram.py::test_vis1_composites_are_drawn_as_groups`; `tests/test_diagram.py::test_vis1_dot_export` |  |
| VIS-2 | Must | Done | `tests/test_diagram.py::test_vis2_results_color_utilization_and_mark_bottlenecks` |  |
| VIS-3 | Must | Done | `tests/test_diagram.py::test_vis3_static_notes_show_specs_profiles_and_distribution_shapes`; `tests/test_diagram.py::test_vis3_run_notes_carry_warnings_bottlenecks_and_latency`; `tests/test_diagram.py::test_vis3_real_code_is_called_out` |  |
| VIS-4 | Must | Done | `tests/test_diagram.py::test_vis4_item_kinds_have_icons_and_a_legend` |  |
| VIS-5 | Should | Done | `tests/test_diagram.py::test_vis5_animation_embeds_diagram_and_events`; `tests/test_diagram.py::test_vis5_animation_script_is_valid_javascript` |  |
| VIS-6 | Must | Done | `tests/test_diagram.py::test_vis6_cli_diagram_formats`; `tests/test_diagram.py::test_vis6_mcp_diagram_and_animate` |  |
| VIS-7 | May | Done | `tests/test_live.py::test_vis7_run_waits_for_the_first_viewer_and_is_paced`; `tests/test_live.py::test_vis7_cli_live`; `tests/test_live.py::test_vis7_mcp_live_tools`; `tests/test_requirements_audit.py::test_vis7_png_through_cairosvg`; `tests/test_requirements_audit.py::test_vis7_a_long_chain_wraps_onto_rows` | PNG and the wrapped layout had no test until this audit. The live page was watched by the user on 2026-12-26: it looked like the replay and seemed fine. |
| VIS-8 | Should | Done | `tests/test_diagram.py::test_vis8_mermaid_carries_nodes_edges_colours_and_notes`; `tests/test_diagram.py::test_vis8_d2_has_containers_edges_and_styles`; `tests/test_diagram.py::test_vis8_excalidraw_scene_is_valid_and_bound`; `tests/test_diagram.py::test_vis8_drawio_xml_is_valid_with_vertices_and_edges`; `tests/test_diagram.py::test_vis8_animated_svg_is_smil_without_script`; `tests/test_diagram.py::test_vis8_render_d2_uses_an_engine_on_path` |  |
| NFR-1 | Must | Done | `tests/test_requirements_audit.py::test_nfr1_python_and_a_light_core` | The MCP SDK, the optimizer, charts and PNG are extras. |
| NFR-2 | Must | Done | `tests/test_requirements_audit.py::test_nfr2_every_requirement_has_an_audit_row_naming_a_test_that_exists` | Until this audit a mention of the id, or of a range holding it, in any test file was enough. |
| NFR-3 | Must | Done | `tests/test_golden.py::test_golden_event_log_digest_is_stable` |  |
| NFR-4 | Must | Partly | `tests/test_golden.py::test_performance_budget_hundreds_of_components` | A fixed floor of 100k events/s in the suite. There is no CI for this repository and no comparison with an earlier run; the floor failed once under heavy machine load and passes alone. |
| NFR-5 | Must | Done | `tests/test_requirements_audit.py::test_nfr5_the_license_is_mit` |  |
| NFR-6 | Must | Done | `tests/test_golden.py::test_simpy_is_isolated_to_the_engine_package` |  |
| NFR-7 | Must | Done | `tests/test_engine.py::test_virtual_clock_advances_without_wall_time`; `tests/test_golden.py::test_simpy_is_isolated_to_the_engine_package` | The thread-based prototype is gone from the tree; the simulation runs in one thread on the virtual clock; threads are started only by the live view's server and by the experiment runner, to feed its worker processes. |

### Should and May items in detail (2026-12-22)

| Item | Status |
|---|---|
| ENG-7 external adapter | Superseded by SIL-1..7 (2026-12-22): `ExternalCall` takes a Python callable, an importable function, a JSON-lines subprocess or an HTTP endpoint, reports or measures timing, records calls; `Model.swap`, `proxim run --swap`, `proxim swap-compare`, MCP `swap_component` and `compare_swap`. Hardware-in-the-loop (SIL-8) remains a May. |
| LIB-3 storage and network specs | Done: generic HDD, SATA and NVMe SSDs, SATA/PCIe/USB-C/UART links, Ethernet links, switch, WAN delay. |
| LIB-5 spec inheritance | Done: `extends` chains resolved by the Library. |
| IMP-3 fio JSON and blktrace | Done. blktrace (2026-12-22): `import_blktrace` reads the text `blkparse` prints; per device and direction each request issued (D) and completed (C) gives a duration (D to C), a wait (Q to D, from the first bio of a merged request) and a size; `<device>/arrivals` holds the gaps between Q instants; extras carry IOPS, bandwidth and the peak and mean number of requests in the device (`queue_depth`, `mean_in_flight`). `propose` turns that into a Server (capacity = peak in flight), a wait Delay and a Source; no hourly profile is proposed from trace-relative time. A test wires the proposed Source and Server together and gets the traced queue wait back within 25%. First written against blkparse's documented format; since run over published output and over captures of a real device (see the two blktrace sections below). |
| IMP-4 iperf3 and ping | Done. |
| ANA-6 stability flags | Done: saturation, growing queues, growing WIP, drops. |
| VAL-4 calibration history | Done (2026-12-22): `calibrate --store` records each calibrated parameter with its resolved value and originating spec; `proxim history` and the MCP `calibration_history` tool list them with drift (first vs last mean) per spec and parameter. |
| MCP-5 CLI with identical JSON | Done for run, experiment, sensitivity, optimize, import, propose (`--format json`). |
| NFR-4 performance | Benchmark test in `tests/test_golden.py` (>= 100k events/s). Measured 2026-12-22 on this WSL machine: the packing line ran 2.95M events in 15.2 s (194k events/s, 210 MB), so 10M events take about 50 s. |
| NeXosim backend, GUI | Not started (Later). |

### Additions after modelling a real latency-bound system (2026-12-21, home-projects loop)

| Item | Status |
|---|---|
| CMP-7 `Poller` component | Added: periodic release on a fixed tick schedule with per-tick overhead, individual or batch release, and `uptime`/`downtime` availability. Needed for cron jobs, sync timers and polling loops, which dominate latency in low-utilization systems. |
| ANA-1 latency breakdown | Added: `analysis.latency_breakdown` attributes end-to-end latency per stage (wait vs. time inside) from kept items; `Unbatch` carries the batch's stages into each child. Utilization-based bottleneck ranking says nothing useful when every component is under 1% busy. |
| Scaling expression parameters | `with_overrides({path: {scale: f}})` now wraps an `{expr: ...}` value, so sensitivity and optimization work on expression-valued service times. |
| Not yet modelled | Time-of-day arrival profiles (non-homogeneous Poisson sources), calendar-based schedules (`start` offsets stand in), explicit failure/retry paths (zero failed runs in the measured window). |

### Additions after building the CI/CD model from GitHub Actions history (2026-12-22)

| Item | Status |
|---|---|
| IMP-1 step-name normalization | GitHub Actions step names lose the `Run ` prefix and `@<ref>` suffix so one logical step aggregates across action versions. |
| IMP-1 arrival process | The importer records gaps between runs as `triggers` records of kind `arrival`; `propose` turns them into a `Source` spec. |
| IMP-5 wait specs and slugs | `propose` emits a `Delay` spec for a job's measured queue wait and names specs as slugs; provenance notes say when the empirical fallback was used and which parametric family was closest. |
| CMP-8 `library:` key | A model file lists spec directories relative to itself, so a model and its measured specs travel together. |
| CMP-6 conditional steps | A step's `when: {attr: value or [values]}` runs it only for the jobs whose attribute matches; a skipped step is done at once and takes no server, what depended on it goes ahead, it is left off the critical path, and the step table counts the skips. For a workflow whose first job decides which of the others run (2026-12-24). |
| CMP-6 shared pools | Step items carry a `pipeline` attribute so several pipelines can share one runner pool and route completions back with `FanOut by_attr`. |
| ANA-1 breakdown fixes | A `Pipeline` job and a broadcast copy no longer carry an open history entry; the breakdown is reported per (kind, sink) when one kind ends in several sinks. |
| Observed limitation | Heavy-tailed arrival gaps resampled i.i.d. reproduce the mean rate but not the day/night pattern; counts vary widely between seeds, so compare scenarios with common random numbers rather than reading one run. |

### Additions after rebuilding the home-projects loop from measurements (2026-12-22)

| Item | Status |
|---|---|
| CMP-7 Source `profile` | Non-homogeneous arrivals by thinning: 24 hourly weights, mean rate preserved; `propose` derives the profile from arrival instants (`--tz-offset`). |
| CMP-7 Source `schedule` | Daily clock times (`["07:07"]`) replace `start`/`interarrival` arithmetic for cron-like sources. |
| CMP-7 Server `failure` | Probability or expression; failed items leave by an optional `failed` port after spending their service time, carry `tries`, and can be routed to retry loops or sinks. |
| CMP-8 default ports | An unqualified endpoint resolves to `in`/`out` when a component has several ports; optional output ports may stay unconnected. |
| VAL-1/VAL-2 in practice | The loop model's poller overhead is calibrated against the measured pickup wait and `examples/home_projects_compare.py` reports the model's error against the measurement run it was built from. The value moved 36 s (fit against the per-item wait, the wrong statistic) to 60 s (fit on 3-day runs, 26 samples) to 20 s and then 30 s once arrivals were modelled as bursts (56-day runs, batch_age p50 within 0.3%); the calibration history records all three. |
| Measured, previously estimated | Droplet build (38 journal samples, median 92 s), droplet sync run (1.7 s median), brain fetch (3 to 4 s), HTTPS hop to the droplet (40 requests). Still estimated: the two git pushes, task launch and WSL wake on the brain. |

### Changes from the first agent-driven run (2026-12-22)

A fresh agent was given only the measurement files and the question; it reached the same
recommendation in 30 minutes and listed where the tool got in its way. Each item below was
fixed with a test in `tests/test_agent_feedback.py`.

| Finding | Change |
|---|---|
| Latency breakdown appeared only with `keep_items` | Sinks accumulate per-stage totals as items complete; the breakdown is always present. |
| A csv `kind=wait` row was treated as service; waits became `Server` specs | `kind=wait` rows are waits; a waits-only component becomes a `Delay` spec. |
| `propose` printed hundreds of samples | Printed output summarizes sample lists (`--full` to print them). |
| Poller `availability` reported 2.0 after warm-up | Warm-up reset no longer double counts the up level. |
| Sensitivity on one parameter re-randomized the component's other draws | Every parameter has its own random stream (NFR-2 golden digest updated deliberately). |
| No way to unset a parameter in a scenario | `path=null` removes the override and falls back to the type default. |
| Measured brain pickup is per run, model exposed only per item | Poller reports `batch_age` (oldest item's wait per run) and `batch_size`. |
| `experiment` printed means only; paired differences were Python-only | Report and JSON carry paired differences vs the first scenario with CI and p-value. |
| Validation loop was Python-only; metric map format undocumented | `proxim compare` and `proxim calibrate` with `--map <path>=<component>:<field>:<stat>`; format documented. |
| Distribution and scenario syntax undocumented | README section with one example per distribution, unit strings and `null` in scenarios. |
| `Server` could not slow down under load | `load_factor` expression over `state.queue/busy/in_system`; the disk example needs it past saturation. |
| Step failures in CI | `Pipeline` steps take `failure`; `propose` writes step and job failure rates from recorded conclusions. |
| A batch reaching a Sink lost its members' latency | The Sink completes the members as well, each from its own creation, with the batch's stages carried into the breakdown; members do not count toward an `items=` stop. |

### A saturated system (2026-12-22, local disk at queue depths 1 to 128)

Both home-projects models are latency bound (timers, mostly idle servers), so they never
exercised the queueing core. A closed-loop O_DIRECT read benchmark on this machine's disk
did: throughput saturates near 27k IOPS at depth 8 to 16 and falls to 22.5k by depth 128.

| Finding | Change |
|---|---|
| A plain multi-server model fits up to saturation but overpredicts IOPS by 20 to 26% past it | `Server.load_factor` expression over `state.queue/busy/in_system` inflates service under load. |
| A linear inflation overshot (IOPS 36% low at depth 128) | A saturating form `1 + a*(1-exp(-excess/capacity))` with `a` calibrated on depth 32 alone predicts depths 64 and 128 within 6% IOPS and 3% latency. |
| Calibrate-then-predict as a script | `examples/disk_queue_depth.py`: capacity from depths 4 to 16, slowdown from depth 32, held-out depths 2, 64, 128. |
| MCP lagged the CLI | `calibrate` takes `metric_map` and records history; `run_experiment` returns paired `comparisons`; `analyze_bottlenecks` includes the latency breakdown. |

### Changes from the second agent-driven run (2026-12-22, CI model through the CLI)

The second fresh agent reached the same CI conclusion (the 5-minute deploy timer is the lever,
runners are not) and reported 13 friction points; each is fixed with a test in
`tests/test_agent_round2.py`.

| Finding | Change |
|---|---|
| The shipped CI example failed `proxim compare` because `droplet_build` did not match the measured `droplet-build` | Names are matched after normalization (case, hyphen/underscore/space); a measured `job/step` matches a Pipeline step; the no-match error lists both sides' names. |
| `--map ...:service:...` silently matched nothing | `service` is accepted as `duration`; any other field is an error naming the two valid ones. |
| Pipeline steps carry half the latency but could not be overridden | `<pipeline>.steps.<step>.duration|failure` works in overrides, scenarios, `--space` and as sensitivity knobs; `with_overrides` deep-copies (steps were shared with the live model). |
| A 6-hour run of a 7-a-day source printed empty tables with no warning | Reports open with warnings for silent Sources, kinds that never completed and kinds under 30 completions; empty critical paths are dropped. |
| `code_push` latency mixed five sinks | The Items table adds `kind @ sink` rows with the metric path (`components.<sink>.latency_by_kind.<kind>`). |
| No way to list metric paths from the CLI | `proxim metrics MODEL` or `RUN.json`, with values and units. |
| Bare numbers in experiment, sensitivity, compare and calibrate tables | Every table formats a metric by its dimension (`analysis.metric_dimension`). |
| Sensitivity listed seven `-0` rows and a wide-CI knob as significant | Zero-effect knobs are summarized in one line; a CI wider than twice the effect is flagged. |
| Calibrate replaced a distribution with a constant and reported a worse score as "best" | Before/after scores with a no-improvement warning; `--space path=scale:lo:hi` keeps a distribution's shape. |
| `proxim specs` could not see a model's `library:` directories | `--library DIR` and `--model MODEL.yaml`; the error mentions PROXIM_LIBRARY. |
| No command summarized a measurement run file | `proxim measurements RUN.json`. |
| "0.00872 ns" float noise | Times under 1 ns print as 0 s. |

### Changes from the agent-driven MCP round (2026-12-22, loop model through Session tools only)

A fresh agent using only the MCP tool methods and their docstrings reached the same conclusions
(timers dominate, 1-minute timers cut the mean 48%, PC-always-on is not significant at n=5) and
reported 21 friction points; the fixes are tested in `tests/test_agent_mcp_round.py`.

| Finding | Change |
|---|---|
| `import_model(yaml_text)` could not resolve a model's relative `library:` | `base_dir` argument, `import_model_file(path)`, and an error that names the declared directories and PROXIM_LIBRARY. |
| `describe_model` dumped every empirical sample (75 KB) | Sample lists are summarized unless `full=True`. |
| A wrong `metric_map` field returned a silent null; a wrong shape was a Python error | Validation names the shape; a mapped field with no samples warns "did you mean wait"; `unmatched_measured`/`unmatched_simulated` are listed; `describe_measurements` shows each component's duration and wait counts. |
| Only 1 of 4 measured components auto-matched | A component also matches by its spec's last name segment (`home-projects/apply-inbox` matches `apply-inbox`). |
| Scenario without a name was a KeyError | Scenarios with overrides are named after them; a bare scenario needs a name. |
| No path from an experiment to a prediction | `record_prediction(experiment_id, scenario)` records the scenario's means. |
| Derived models were indistinguishable | `clone_model`; calibrate/optimize name their copies and `status` shows `derived_from` and `how`; responses no longer embed the whole model, calibrate returns its trials. |
| A rejected calibration still looked calibrated in the history | History entries carry `improved`. |
| Significance at 2 replications | Experiments and sensitivity carry a warning below 3 replications. |
| Internal batch kinds listed as items with 0 completed | Kinds no Source emits are left out of the Items table when nothing completed. |
| `save_session` under-reported; persistence of predictions undocumented | Counts for experiments and measurements plus the store path; docstrings say what lives where. |
| `2w`, `1 minute` rejected | Unit aliases for weeks, minute(s), second(s); `list_units` tool. |
| Optimize trials could not be reproduced | Each trial carries its seeds. The "exactly 100 s apart" objectives were real: the downstream 5-minute sync grid quantizes each event's latency change to whole periods. |

### Recalibrating the loop model (2026-12-22, later)

| Finding | Change |
|---|---|
| The measured pickup wait is from the oldest event a run picked up, not the per-item wait | Validation and calibration now compare it with the poller's `batch_age`; the overhead moved from 36 s to 30 s. |
| A 3-day calibration run had 26 pickup samples and its p50 swung 20% between seeds | Comparisons report `n_simulated` and warn under 30 samples; the calibration was redone on 56 days. |
| `path=null` left a spec's value in place | A component built from a spec keeps an explicit null, overriding the spec too; survives YAML. |
| Phone syncs push several events at once (335 bursts of 720 events, mean 2.15), so the brain ran 12 times a day in the model against 7.5 measured | `Source.burst` (items per arrival) and `propose --burst-window`, which fits the gaps between bursts and the burst sizes. |
| Three runs in 29 days waited hours because the PC was off | `brain_poll` carries `uptime`/`downtime` from those outages: the mean wait gains the measured tail without moving p50 or p90. |

### Visualization (2026-12-22)

| Item | Status |
|---|---|
| VIS-1 layered diagram, DOT | Done: `proxim/diagram.py` (own layout: cycle breaking, longest-path ranks, barycenter ordering, composites grouped); `tests/test_diagram.py`. |
| VIS-2 run overlay | Done: utilization colours, #1..#3 badges, flow-weighted edges, queue labels, util/wait/in/dropped per box. |
| VIS-3 callouts, distribution sketches | Done: numbered notes from `analysis.warnings`, `stability`, `bottlenecks`, sinks' latency, real code, specs, profiles, outages, pollers' batch age when nothing is busy. |
| VIS-4 item kind icons | Done: Okabe-Ito colours, six shapes, legend. |
| VIS-5 animation | Done: `animation_html` replays create/send/receive/complete/fail/drop rows from a trace-level log; Source `create` rows now carry `item_kind` (golden digest updated deliberately). Watched in headless Chrome on 2026-12-22 (see "First look in a real browser"). |
| VIS-6 CLI and MCP | Done: `proxim diagram` (svg/dot/png/html, `--results`, `--animate`, `--window`), MCP `diagram` and `animate`. |
| VIS-7 PNG, wrapping, live view | Done (2026-12-22): PNG through the `png` extra; long chains fold into rows (`--max-columns`); live view in `proxim/live.py` (`LiveServer`: run thread with `Model.run(on_event, on_engine)` hooks, heartbeat thread, `ThreadingHTTPServer` with `/`, `/events`, `/status`, `/stop`, `/results.json`, `/report.md`, `/diagram.svg`), the page in `diagram.live_html` sharing the replay's token script; `proxim live`, MCP `live`/`live_status`/`stop_live`; `tests/test_live.py`. A paced engine gets a silent half-second pulse process so stop requests are seen between sparse events. Not yet watched in a real browser by the author. |
| VIS-8 text exports, SMIL SVG | Done (after a cold-drive round, below): `proxim/diagram_export.py` builds Mermaid, D2, Excalidraw and draw.io from the same `build_graph`/`layout`; `animated_svg` replays `animation_events` as per-item `animateTransform` tracks (positions computed in Python). Mermaid output checked against the Mermaid 11 parser; Excalidraw/draw.io checked as JSON/XML and by element bindings; D2 checked by syntax only (no renderer available in this environment). Keywords of either language are suffixed in identifiers. |

### Changes from the cold-drive agent round on diagrams (2026-12-22)

A fresh agent drew the four example models, looked at the rendered pictures, read the
animation data and script, and drove the MCP tools; it reported 28 points. Fixed:

| Finding | Change |
|---|---|
| Animation drew every queued item at the origin: `send` targets are port-qualified (`runners.in`) and never matched a node | Targets are resolved to the component; items wait to the left of it and the corner count shows waiting · in service (checked headlessly with jsdom: CI run mid-way shows runners 1 waiting · 4 busy). |
| Items made inside the run (pipeline steps, batches, poller runs) had no kind and were grey | Their kind comes from the component that made them (Pipeline → step, Batch/Poller → their `kind`). |
| `--window` with `--max-events` crashed; the cap was applied before the window; a window outside the run gave a traceback naming a flag `diagram` lacks | Window first, then the cap; one-line errors; the page and the command say what fraction of the run is embedded. |
| A windowed replay opened empty with the clock at 0 | The state at the window start is embedded (items already in flight); the clock shows absolute simulated time. |
| Speed slider could not go slow enough for microsecond models | The range is derived from the replayed span: the whole span in twenty minutes to in three seconds. |
| MCP `animate` reported the un-windowed row count | Returns rows animated, rows in the window, the interval, the coverage of the run and a warning when truncated. |
| Results JSON without a model, `--window 1h`, `--out x.pdf` gave tracebacks or silent SVG | Clean messages; PDF is pointed at `--format dot` and Graphviz. |
| A sink's note blended item kinds | One note per kind at each sink. |
| Edge labels clipped by node boxes | Wider column gap, two-line labels on a white backing, placed in the gap. |
| Feedback loops ran off the canvas and were indistinguishable | Right margin reserved; each loop at its own depth, labelled with its source. |
| Sinks sat mid-picture | Sinks go to the last column. |
| Shared resources were invisible (the loop's `run_lock` is the run's #1 bottleneck) | Resource pills under the graph, dotted links to holders, utilization colour and the #1 badge when the resource is the bottleneck; a note names the holders. |
| A Pipeline's DAG was a truncated string | The steps are drawn as a small DAG inside the box, the most common critical path highlighted and listed in a note. |
| FanOut/Batch/ProcessorSharingServer parameters missing | Required parameters are always shown (policy, attr, weights, rate, size, kind, timeout, uptime, downtime, schedule). |
| Parameter summaries misleading (`~` on integers, `size: constant ~0 B`, no spread) | Constants print plain, zero sizes are dropped, normal/lognormal show mean ± std, uniform and triangular their bounds, empirical its n and mean; the spec name is a line on the box instead of a note. |
| #3 badge on an idle component; legend boilerplate | Ranks 2 and 3 need 50% utilization; legend lines appear only when they apply. |
| Wide models unreadable | Chains fold into rows after `--max-columns` (default 8), with edges routed through the gap between rows. |
| Tokens jumped instead of moving; poll ticks invisible | Tokens glide between slots; a Poller's box flashes on each tick. |
| No Composite YAML example in the README | Added under Model YAML. |

Not changed: `4 KiB` prints as `4.096 KB` (decimal units throughout); PNG stays CLI-only; the
exposed-port mapping of a Composite is not drawn.


### Changes from the cold-drive agent round on the diagram exports (2026-12-22)

A fresh agent drove the Mermaid/D2/Excalidraw/draw.io exports and the SMIL SVG from the
docs alone. Everything it reported was fixed and tested:

1. `proxim run --save` never carried the event log, so "animate from a saved results JSON"
   could not work; the JSON now holds `event_log` (level and rows) when the log has rows,
   and `Results.from_dict` rebuilds it.
2. The SMIL SVG never freed a waiting/in-service slot, so tokens marched off the canvas
   on long runs (80% of positions below the picture at 24 h); slots are now allocated
   and freed per token.
3. MCP `animate` passed `max_events` to the run as its event limit and then reported
   full coverage; it now caps only the replay, and the response says what was cut.
4. The 3000-item cap was silent; the replay now stops where the last animated item
   appears, the picture says "first N of M items", and CLI/MCP warn.
5. draw.io: the diagram name was not escaped (malformed XML for `<`/`&` in a title).
6. Replay length: 0, negative, nan, inf were accepted; now rejected before the run, and
   `--seconds` takes units like every other time flag.
7. Mermaid labels are escaped with Mermaid's entity codes (`#lt;` ...) since htmlLabels
   is on; D2 notes blocks are HTML-escaped.
8. The text formats dropped things the SVG shows: pipelines now show their DAG as
   levels (parallel steps joined by ·, not a false sequence), resources carry their
   bottleneck rank and utilization colour in every format, each format has a legend
   (kinds, utilization bands) and a Notes box (Mermaid had notes only as comments),
   Mermaid gets a frontmatter title.
9. Excalidraw: arrow boxes match their points, labels are sized to their text and
   feedback labels sit on the loop.
10. `--animate` with neither `--out` nor `--format` now means the HTML page, as documented.
11. Windows are validated (start before end, not negative) and `--max-events 0` is
    rejected, all before the simulation runs; the truncation note names the row kinds
    it counts and uses time units.
12. Format, window and replay-length errors come before the run, not after it.
13. `--out x.mmd --format d2` says that the flag wins; sizes under 1 KB print in bytes;
    `mmd` is a format alias; `.json` writes Excalidraw.
14. Items still in flight at the end of the replay stay visible.
15. draw.io composites are containers with children in relative coordinates, so moving
    the group moves its parts; edges carry flowAnimation on bare models too.
16. MCP responses add `items_animated`, `seconds`, `warnings`, and `omits` (what a text
    format cannot carry from the SVG).

After seeing D2's own renderings (dagre suits the CI model, ELK the loop), the user asked for
rendering through the D2 package: `proxim/d2render.py` finds `d2`, `d2-svg` or the
`@d2lang/d2` package (PROXIM_D2_PACKAGE, cwd, npm global root), pipes the text through it and
surfaces D2's compile errors; `--render`, `--layout`, `--sketch` on the CLI and `render`,
`layout`, `sketch` on MCP `diagram`. Tested with a stand-in engine on PATH; the real-engine
test runs only where one is installed.

### Changes from the cold-drive agent round on the blktrace importer and the live view (2026-12-22)

A fresh agent wrote its own blkparse traces from its knowledge of the format, carried one
through import, propose, model and compare, and drove `proxim live` with curl. Its 25 points,
each fixed with a test unless marked:

| Point | Change |
|---|---|
| A front merge (F) took the wait from the last bio | The merged request waits from the older of the two Q instants, as a back merge already did. |
| A read and a write in flight on one sector were mispaired (42 of 4000 requests lost on a random read/write trace) | Requests are keyed by device, sector and direction, first issued first completed. |
| The read and write Server specs each carried the whole device's capacity, so the obvious two-Server model had twice the slots (queue wait 94% low) | A device with more than one direction also gets a whole-device component and spec (`<prefix>/<device>`, with its read fraction); the per-direction descriptions say the capacity is shared and name it. |
| Pacing wake-ups were counted as events (157 against 147) and the counter ran while nothing happened | The wake-ups are taken out of the engine's count; a paced run counts what an unpaced one does. |
| The same clock message was sent twice | The heartbeat skips a message identical to the last. |
| Flushes vanished without a trace | `flushes` in the metadata; the docstring says a flush has no record and that a write with a preflush waits for it. |
| A completion with an error became an ordinary record | Left out and counted in `errors`. |
| Metadata counters could not be seen from the CLI; requeues, splits and skipped lines were not counted | `proxim import` and `proxim measurements` print the metadata and the per-component facts; `requeues`, `splits`, `lines_skipped` added. |
| A device-mapper layer gave a second arrival stream and alarming "completions without dispatch" | A device that never issues is left out and listed in `devices_without_dispatch`. |
| Requeue and split behaviour was unstated; a split counted as two arrivals | Documented; the remainder of a split is not an arrival and waits from the original Q. |
| A request completed in parts took the first part's end and counted the second as an orphan | The record ends at the last part. |
| The `-wait` Delay beside a Server with capacity invited double counting | The spec description and the README say to use one or the other. |
| MCP `propose_specs` returned 66 KB of samples and did not say nothing was saved | Sample lists are summarized (`full=true` for all), `add_to_library=true` adds the specs to the session library, and the answer carries a note. |
| MCP blktrace option `device` gave a raw TypeError | The error names the one option, `devices`. |
| All-null `wait:` block on arrival components; float noise; `block_size` was a mean; rates ran to a trailing message line | Printed summaries drop the empty block; times are rounded to the trace's nanosecond; `block_size` is the most common size beside `mean_request_bytes`; rates span the I/O events only. |
| A stop read `predicate` | `stop_reason` is `stopped`. |
| Stopping before a viewer connected was reported as a failure | It is a note (`status()["note"]`), not an error; the CLI exits 0. |
| First Ctrl-C stops the run and a second quits, unstated | README. |
| A piped report appeared only at exit | stdout is flushed after the report. |
| `--duration banana` printed a traceback; `--speed nan` and `inf` were accepted | Clean errors. |
| `viewers` stayed at 1 after the last viewer left a finished run | The stream checks for a departed viewer every second once the run is over. |
| The summary listed kinds that never reach a sink (`step: 0 completed`) | Left out when other kinds completed. `completed` in `/status` is documented as items that reached a Sink. |
| `/status` undocumented; the saved JSON's size | README: `/status`, and that the save carries the event log so it can be replayed. Not changed: the log stays in the save. |
| `LiveServer` had no context manager; `help(serve)` showed `**kw` | `with serve(...) as srv:`; explicit signature. |
| `stop_live(close=True)` lacked `closed` for a finished run | Not reproduced: a test now pins `closed` for a finished run. |


### blktrace against published blkparse output (2026-12-22)

With no blktrace here, an agent fetched blkparse output people had posted (the blktrace user
guide, kernel mailing lists, Q&A sites: 26 sources, about 1,000 event lines from 2005 to 2024
kernels, SCSI, NVMe, md and device-mapper) and the importer was run over all of it. It read
12 of them into records and refused the other 14, each for a reason that holds: excerpts with
no request both issued and completed, or only stacked devices. What real output showed that
the hand-written traces had not, each fixed with a test built from the real line shapes:

| Seen in real output | Change |
|---|---|
| Older kernels print a split (X) and then G/I/D for both halves with no second Q; device-mapper prints runs of X after one Q | The remainder inherits the original Q through any chain of splits, with or without a Q of its own. |
| A write with a flush ends with a last completion that carries a sector and no size (`C WS 327649536 [0]`) | It completes a request still issued there and is otherwise ignored, not counted as an orphan. |
| SCSI passthrough commands (`D R 36 [sdparm]`, `C R [0]`) | Not block I/O: counted in `passthrough`. |
| A one-CPU run prints `CPU0 (...)` and `Events (...)` with no `Total` block; `-s` adds per-process blocks | The device name is taken from any of the three headers; per-process blocks are not counted as skipped lines. |
| Two captures pasted into one file interleave when sorted and crashed the partial-completion bookkeeping | No crash. |
| A trace of only md or dm devices, or of completions alone | The error says no device issued a request and what to trace instead. |

The samples themselves are not in the repository (other people's posts).

### blktrace on a real device (2026-12-22)

Five captures of this machine's WSL2 virtual disk (kernel 6.18, blktrace 2.0.0, taken in a
privileged container since sudo wants a password here), each under a four-second fio job with
fio's own JSON kept beside it: 3.6 million blkparse lines in all. Every one imported with no
skipped lines; the largest (2.16 million lines) in 5.6 s.

| fio job | requests: blktrace / fio | time in device (D to C) mean | fio completion latency mean | queue depth: recovered / set |
|---|---|---|---|---|
| random read, depth 1 | 26,005 / 26,005 | 129 us | 152 us | 1 / 1 |
| random read, depth 16 | 360,208 / 360,207 | 146 us | 173 us | 16 / 16 |
| random read 70% write 30%, depth 8 | 134,669 + 57,599 / 134,669 + 57,599 | 145 us, 86 us | 173 us, 131 us | 8 / 8 |
| random read paced to 2,000 a second | 7,932 / 7,932 | 154 us | 166 us | 8 / 64 allowed |
| sequential 64 KiB write, fsync every 8 | 11,304 / 11,304 | 100 us | 128 us | 2 / 1 |

The time in the device is 12 to 45 us under fio's latency throughout, which is the path above
the block layer that fio's clock includes. The paced capture went through the whole loop
(import, propose, a Source and a Server from the proposed specs, compare): service mean -0.8%,
p50 +1.5%, p95 +4.7%.

What the real disk showed, each fixed with a test:

| Seen | Change |
|---|---|
| The disk is shared. During the depth-1 job, journal and writeback bursts put 266 requests in the device at once and 14 ms writes in the tail, so the proposed capacity was 266 | `processes` (`--process fio`, MCP option) keeps the requests those processes queued; `queue_depth` and `mean_in_flight` count the kept requests, `device_peak_in_flight` the device; the metadata lists the processes seen. |
| Queue to issue was a steady 2.5 us of block-layer overhead; the model said 0 and `compare` called it -100% three times (score 0.51 for a model within 5%) | The negligible rule measures against the component's mean duration as well as the field's own mean. |
| Finding the most common request size took a pass per distinct size | A counter. |

`tests/fixtures/blkparse_real.txt` holds the first 400 fio requests of the mixed capture (other
processes' lines removed). The full captures stay out of the repository.

### Changes from the cold-drive agent round on the real disk captures (2026-12-22)

A fresh agent was given the five captures and fio's JSON and asked to build a model of the disk
from them, cold. It raised 20 points. Fixed, each with a test unless marked:

| Seen | Change |
|---|---|
| A proposal from 360,000 samples was a list of 360,000 numbers | Empirical specs keep at most 2,000 values (means of equal-count groups); each proposal carries a self-check of mean, p50 and p95, and falls back to empirical when a fitted shape misses by over 10%. |
| IOPS from the trace differed from fio's by the idle time at either end | Rates are taken over the active window, per direction; all six job directions now equal fio's. |
| `calibrate` refused `1ms` in a search space, and could not target a measured fact such as IOPS | Unit strings in bounds; `--map path=comp:iops`; throughput auto-maps to measured `iops`. |
| fsync and flush were counted and not timed | `<job>/sync` from fio and `<device>/flush` from blktrace, with durations. |
| fio's configured depth and the depth seen in the device were one number | `configured_iodepth` beside `queue_depth`, `peak_in_flight` and `mean_in_flight`. |
| A closed loop (no Sink) was reported as two errors, and its always-busy device as a third | One `closed_loop` note naming the device and its throughput; saturation in a closed loop is a note. |
| A closed loop built from the trace ran 13% too fast, since fio's latency includes time above the block layer | `time_outside_device(blk, fio)`, `proxim measurements BLK --fio FIO`, MCP `describe_measurements(..., fio_measurement_id)`: 20.4 us of 152.3 us on the depth-1 capture. |
| The same file had a new measurement id on every import | The id is a digest of the run's content, the same from the CLI and MCP. |
| Import YAML printed seventeen-digit floats; facts had no units; `import -h` did not say what each kind reads | Six significant digits; units on bandwidth, sizes, IOPS; an epilog per kind (no test for the epilog). |
| `sensitivity` on a throughput ranked every gain as a loss, silently | A note pointing at `--maximize` (no test). |
| The component reference and the `Session` class were hard to find | README points at `proxim types -v`; `Session` has a docstring (no test). |
| The disk example reads as the device's limit | README and the example say it measures a Python benchmark; fio reached 90,000 a second at depth 16. The example prints progress. |

### Changes from the cold-drive agent round on the depth sweep (2026-12-22)

A fresh agent imported the depth 1, 8 and 64 captures, built a closed loop for depth 8 from the
proposed specs and ran the sweep example, with the README and the CLI help only. It raised 14
points. Fixed, each with a test unless marked:

| Seen | Change |
|---|---|
| The proposed service time was 4.5% over the trace's mean (162.2 us against 154.7 us) | Condensing a long sample to 2,000 values split it into groups of 6 and 5, the longer ones at the small end. `condense` now gives every group the same length, a fraction of a sample at the edges, and keeps the mean exactly. The example's data was rebuilt with it. |
| fio's samples had a mean of 180.6 us beside fio's own `latency_mean` of 165.2 us | Samples rebuilt from fio's percentiles follow a power curve between percentiles, the power chosen so their mean is fio's; the percentiles stay where fio put them. |
| The Delay from `measurements --fio` made a closed loop 4.5% too fast once the service time was right: 8 / 43,319 is 184.7 us, fio's latency 178.8 us | The table adds one pass (depth / IOPS) and the time outside per pass (27.6 us against 21.7 us at depth 8), and says to use it for a closed loop. |
| `measurements blk1.json --fio fio8.json` printed a table without complaint | A warning when the trace's rate and fio's differ by over 10%. |
| The depth-1 spec has `capacity: 1` and the loop of 8 ran at 6,196 a second | The description says the capacity is what this job reached and to set it to the depth being modelled (wording; the number is what was measured). |
| The closed-loop note named two metrics the report does not show | The note carries the throughput and the mean time of a pass. |
| `metrics` had no `--override` | Added. |
| `--map comp:iops` worked and was not in the help; `types -v` did not say `interarrival` is required or how a Merge's inputs are named; the README promised metrics from `types -v` | Help text, `required`, the port syntax, and the README points at `proxim metrics` (no test for the help text). |
| The sweep example: 72 s with one line of progress, a data file with no account of how it was made, a service-input row 2.7% off | Progress line with the count, an `about` in the data file, the per-pass outside time; the service-input row is now within 1.3% and the held-out depths within 6.0% and 7.0%. |

Changed a little later, with a test for the first: fewer than five samples are not fitted a
shape (the samples themselves are the spec, with a note); and when `calibrate` does not improve
on the model it says how many trials of which method ran and that few random trials can miss a
good value. Not changed: a blktrace import without `--device` names components after the file,
so `compare` against a model needs `--map`. (Later: the import now says what each unnamed device
is called and why, and gives the `--device` to name it; with a test.)

### Changes from the cold-drive agent round on `propose --sweep` (2026-12-22)

A fresh agent fitted depths 1, 4, 16 and 64 and predicted 8 and 32 through the CLI and through
`Session` (IOPS -4.2% and -7.2%, time in the device +6.8% and +8.2%), then tried three mistakes.
It raised 12 points. Fixed, each with a test unless marked:

| Seen | Change |
|---|---|
| A fio import among the sweep runs was fitted as a point on the curve (fio's latency, not time in the device): knee 5.3 became 1.8, and the fit looked better | Trace runs are the curve. fio runs given with them are matched by depth and give the time outside the device per pass as a line in the depth (`load_curve.outside`; 21.6 us + 0.70 us x depth on the real sweep). fio runs alone are fitted as they are and the spec says its times include the path above the device. |
| Nothing said what Delay to use at a depth that was not measured | The same line. |
| `compare` had only fio's latency to hold a closed loop's cycle against (+8.4% where one pass is +4.3%) | A fio import records `pass_time` (iodepth / IOPS) for a job with one direction moving. |
| The sweep's spec was named after the depth-1 file | When the captures' components differ in name the spec is `<prefix>/<direction>-under-load`; the README says to import a sweep with `--device`. |
| Depth-1 mean 153.8 us in the proposal and 154.7 us in `measurements`, unexplained | `load_curve.measured` says the requests are those within each job's window, with `base_requests`. |
| A missing sweep file was a raw `[Errno 2]` | "no such measurement run", for every command that loads one. |
| A fixed population still needed an `interarrival`, which had to be guessed | `count` without `interarrival` releases the whole population at the start. |
| The README did not mention `Session` | Two lines beside the MCP command (no test). |

Not changed: `Session` refuses `process` for `processes` (the refusal names the right option, and
unknown options being refused is an earlier decision); `--sweep` before the run swallowed it
(fixed later: the first of the runs after `--sweep` is then the run, and a note says so); a spec's date is UTC; a closed loop at depth 32 takes
about 5 s of wall time per simulated second.

### Engine speed (2026-12-22, asked for by the user)

The cold drives kept meeting it: a closed loop at depth 32 took about 10 s of wall time per
simulated second. Profiled, the time was not in the event loop but in single draws:

| Seen | Change | Before | After |
|---|---|---|---|
| An empirical distribution turned its sample list into an array on every draw; every spec proposed from a long measurement is one | The arrays are built once | 64 us a draw | 2.4 us |
| One draw from a truncated normal went through scipy's generic `rvs` | The inverse of the normal's distribution function, one uniform per draw as before; scipy still serves a truncation beyond six sigma | 177 us | about 4 us |
| A weighted choice and a histogram drew through `rng.choice(p=...)` | The same search of the cumulative weights without its checks; the values from a seed are unchanged, and a test holds them to `rng.choice` | 9.5 and 13 us | about 2 and 4 us |
| A parameter that is absent or a plain number went through the stream lookup and the evaluator, seven times an item | Returned at once | | |

The depth-32 loop: 10.6 s to 3.6 s per simulated second (112 us to 38 us an item). A plain
single-server queue: 32.9 us to about 31 us an item, which is ordinary Python through six
events an item and has no single hot spot left. The golden trace digest is unchanged.

Tried and taken out: letting a hand-off that completes at once skip the event queue. It gave
15%, and changed who runs first at an instant: a server sending an item round a closed loop
began its next service before the item was back in its queue, so `state.in_system` read 7
where it had read 8 (a test caught it). Keeping the old order wherever a receiver is waiting
left about 5%, not worth a second ordering rule.

### proxim's own test suite as a system (2026-12-22, chosen by the user)

The question: where does the suite's time go, and what would workers buy. Three serial runs
(82 to 83 s in pytest, 83.5 to 84.7 s wall, on a machine whose other jobs held the load
average at 26 of 24 cores) gave per-test times from junit XML. Per file: `test_live` 19.2 s
(24%), `test_analysis` 11.8 s, `test_importers` 6.8 s, `test_components` 6.1 s; 17 tests over
a second are 48 s of the 81, and 257 tests under 0.1 s are 3.8 s together.

The model (`examples/test_suite.yaml`): one job, a startup Delay, a Pipeline of 29 steps
without dependencies, a Server of workers. Predictions against real `pytest -n N` runs:

| configuration | model | real | error |
|---|---|---|---|
| serial | 83.3 to 84.7 s | 83.5 to 84.7 s | within the spread |
| 2 workers, by file | 46.3 s | 46.6 s | calibration (startup 6 s) |
| 3 workers, by file | 33.5 s | 30.4 s | +10% |
| 4 workers, by file | 26.6 s | 24.8 s | +7.1% |
| 8 workers, by file | 24.6 s | 25.1 s | -1.8% |
| 4 workers, by test | 28.5 s | 25.3 s | +12% |
| 8 workers, by test | 18.7 s | 18.8 s | -0.5% |
| 16 workers, by test | 16.1 s | 16.2 to 17.8 s | -1% to -10% |

By file, nothing past four workers helps: `test_live` alone is 19 s and the startup 6 s. By
test the floor is the 9.9 s sensitivity test. At 8 and 16 workers the tests themselves ran 11%
and more slower in total (user CPU 87 s and 110 s against 67 s): the machine was full, and the
model has no CPU to contend for.

What the exercise showed in the tool, each fixed with a test:

| Seen | Change |
|---|---|
| CSV rows marked `kind` `step` were proposed as Servers, which a Pipeline step cannot name | They are proposed as Step specs. |
| `compare` and `calibrate` could not be pointed at the two-worker configuration that was measured | Both take `--override`. |
| The model was 25% slow at four workers | Not the tool: the steps were in alphabetical order, and xdist's `loadfile` hands out the files with the most tests first. The example lists them in that order and says so. |
| At 16 workers the new test of cheap draws failed about one run in two | It held a draw to 8 us of wall time, then to 11 times a plain draw; both fail on a full machine. It now shuts the slow paths instead (a generator with no `choice`, scipy's `truncnorm.rvs` made to raise, the empirical array built once). |

A job that completes once gives one sample, and `compare` warned of that once per metric and
said to lengthen the run; fixed later, with a test: one warning for all of them, and for a run
that ended with nothing left to do it says to try other seeds.

A Source could not replay a list of measured items one for one, so a batch of unlike tasks had
to be a Pipeline with a step and a spec each (355 of them for the suite by test). Fixed the next
day, with tests: `Source.replay` is the list of items (work, size, priority, kind, attributes,
`at`); `replay_items(run, by="record"|"component")` and `proxim measurements RUN --replay` make
it from a measurement run. `examples/test_suite_by_test.py` is the suite test by test on that:
4 workers 28.3 s against 25.3 s measured (+12%), 8 workers 18.6 against 18.8 (-1.2%), 16 workers
16.1 against 16.2 to 17.8. The floor is startup plus the longest test, 16.1 s.

Also seen: a `proxim diagram examples/nvme_storage_stack.yaml --duration "2 h"` started by an
earlier session at 12:02 was still running nine hours later on one core. Two simulated hours of
an NVMe stack is billions of events; `diagram` gives no estimate and has no limit.

Fixed the next day, with tests: `run` and `diagram` say on stderr, once a run has taken 10 s of
real time and again each time it has taken twice as long, how much simulated time is done and
how long is left at that rate; `--max-wall TIME` gives up then and keeps what ran. On that same
command the first note reads "3.284 s of 2 h simulated, 6110528 events; about 6.087 h more at
this rate". The engine takes the hook as `Model.run(progress=(after, fn))`. `experiment`,
`sensitivity`, `optimize` and the other commands of many runs say the same of their runs
("18 of 39 runs of this batch done; about 10 s more for this batch"), through
`experiments.on_progress`; a single run inside them that is itself long still says nothing.

Trying that on `sensitivity` showed a mistyped objective ending in a traceback after every run
had finished, and `experiment` printing a table of dashes for a metric that is not there. Both,
and `optimize`, now name the nearest paths and `proxim metrics` (exit 2, with a test). The
runs are still made before the name is checked: which paths exist depends on the run.

The last two points, closed after the sweep, each with a test: a `Merge` times an item that
comes round again (`components.<merge>.cycle`, the time of one pass of a closed loop, named in
the `closed_loop` note); and a shared resource no longer counts a request granted at once as
queued for an instant (`queue.max` was 1 beside a wait of 0).

### The suite's own answer applied (2026-12-24, chosen by the user)

The model of the suite by test said eight workers would finish in 18.6 s and that more would
buy nothing (startup plus the longest test). pytest-xdist is now a dev dependency and `-n 8`
the default. Measured on this machine, loaded at 24 on 24 cores, with 380 tests where the
model had 351: 18.5 to 20.7 s at eight workers over seven runs, 29.8 s at four (model 28.3),
20.7 s at sixteen (model 16.1), 95 s in one process. Every run passed.

The parallel runs raised a warning the serial ones never had: the experiment runner forks its
worker processes, and a process with other threads (an xdist worker here; a live view or a
threaded server elsewhere) can deadlock a forked child that inherits a held lock. Tried and
taken back: starting the workers from a fork server whenever the process has threads. Counted
as the operating system counts them, a process that has loaded the numerical libraries has
dozens of threads, so it was always chosen, and a fork server re-imports the main script,
which broke scripts run from another directory and would re-run any script without a
`__main__` guard. Plain fork stays; the warning is filtered in the tests, and the hazard is
open. No deadlock has been seen.

### Breakdowns and shifts (2026-12-24, first of four directions the user chose to take in order)

Until now only a Poller could be unavailable. A Server with `uptime`/`downtime` or `shifts`
(CMP-10, CMP-11; `proxim/components/availability.py`, `tests/test_availability.py`, every
expectation worked by hand) runs its servers as units that are in working order or not and on
duty or not. A unit off duty or broken withdraws its claim on the queue (`PortQueue.cancel`), so
items wait where their waiting is counted. Servers without either setting take the old path
(golden digest unchanged). Decisions made without the user:

- Time 0 is Monday 00:00, the midnight `schedule` and `profile` already count from.
- `utilization` of such a Server is of the servers able to work (in order, and on duty or
  finishing a job); `utilization_of_clock` is of all servers and hours. Otherwise a desk staffed a
  third of the day would never rank as a bottleneck.
- A repair takes clock time whether or not anybody is on shift.
- Shifts and breakdowns are not offered on a shared `resource` (refused with the reason).
- Found on the way: YAML 1.1 reads an unquoted `17:00` as the number 1020 and `08:00` as text, so
  a Source `schedule: [17:00]` fired at 00:17. `proxim/yamlio.py` loads YAML without base-60
  numbers; all four load sites use it.

Not built: calendars with dates and holidays, a shared calendar named by several Servers,
breakdowns counted in items served, a repair crew as a resource.

### Changes from the cold-drive agent round on shifts and breakdowns (2026-12-24)

A fresh agent with the README and the CLI only: a clinic, a bottling line, twelve deterministic
models worked by hand first (all matched; the one disagreement was the agent's arithmetic), the
other commands, MCP, and deliberate mistakes. Twenty points; tests in `tests/test_availability.py`
(`test_round_*`).

| Found | Change |
|---|---|
| `uptime: 0 s` validated and ran for ever without time passing; a negative `downtime` was accepted | Refused where written; a drawn uptime and downtime that are both zero stop the run with the reason. |
| Stability checks did not know about shifts: "growing queue" for a weekend's orders, "growing WIP" on a run ending off shift, and a truly overloaded clinic only "near saturation" | With working hours in the model the first measured week is set against the last (`growing_wip`, "week against week"); under two weeks an info note says growth cannot be told from the weekly rhythm. The end-of-run queue check is not applied. |
| A Source could not follow a week: patients on weekdays only | Source `hours` (windows like shifts; `interarrival` is the gap while open), and `profile` takes 168 weights. |
| Nothing separated waiting for the shift from waiting for a server | `closures` and `held_over`: items waiting or in hand each time the last server goes off duty; in the Working time table with a sentence saying where that wait is counted. |
| "Jobs interrupted" mixed breakdowns with shift ends | `interrupted` (breakdowns) and `paused` (shift ends), separate columns. |
| The latency breakdown's "mean in" silently held repairs and closed hours | A sentence under the table names the stages it applies to. |
| `sensitivity` did not offer uptime or downtime | Both are knobs. |
| One shift window could not be overridden; raising `capacity` left a window's own capacity behind | `machines.shifts.0.to=23:00`; the README says what a window's own capacity means. |
| Settings that do nothing validated silently (`off_shift` without shifts, `on_breakdown` without uptime) | `validate` warns. |
| `lost_work` had no unit; `optimize` printed its best objective in raw seconds | Both carry the unit. |
| "Exact" was told by exact equality: a difference in the seventeenth place read as significant | A tolerance of one part in a thousand million; the sentence above the table reworded. |
| `from: 8` asked for quotes the README says are not needed; `daily` was undocumented | A bare hour is accepted; messages say "a clock time like 08:00"; README lists the day words. |
| The diagram cut the shift line mid-window and never showed `off_shift`, `uptime_counts`, `on_breakdown` | The line shows whole windows and "+N more"; callouts carry the whole calendar and the breakdown settings. |
| The event log had no pause or resume | `pause` (with why and the time left) and `resume` at debug level. |

Not changed: throughput is printed per second only; MCP `add_component` reports one problem at a
time; `5d12h` is not a duration; no "serve the queue out before closing"; `analyze_bottlenecks`
carries no working-time fields (they are metrics); overtime (`able` above `on_duty`) has no
figure of its own.

### Costs and benefits decide (2026-12-25)

Stated by the user: "figure out costs of each part of the system and just drive costs down rather
than arbitrarily picking a metric to minimize"; "cost and benefit and then minimize cost for the
benefit"; "I want this to be automatic and optimize the right things given all the costs and
benefits". Decided: one objective, benefit less cost, in money; time becomes money through what is
waiting. Costs come from records and carry their source; a benefit nobody has priced is not asked
for as a number: the tool finds what holds across its range and puts what is left as a concrete
trade.

| Requirement | Where | Checked by |
|---|---|---|
| ANA-7b: an amount carries `source` (measured, list, assumed), `low`, `high`, `note`; the report sorts parts by cost with share and source | `proxim/costing.py` (`read`, `ranges`, `costs.ledger`), `analysis.cost_lines` | `tests/test_advise.py` (ledger, per-minute range, six bad entries) |
| ANA-7c: an item's value by lateness (`full`, `until`, `zero_at`), priced from each item's own latency; share done in time | `costing.worth`, `compute(latencies=)` | `tests/test_advise.py` (cliff, slope, a run, an override keeps the curve) |
| EXP-9: `advise` (CLI, MCP tool, `proxim/advise.py`): no-regret change, ladders up and down with price per item and the break-even worth of an item's hour, priced best with range check, `recommended` | `proxim/advise.py` | `tests/test_advise.py` (free change found with no price; sure and unsure ranges, each end agreeing with a run of its own; errors; session and command line), `tests/test_examples.py` (the home-projects model) |

On the home-projects model (ledger in `examples/home_projects.yaml`, from the system's token log,
its price table and the droplet's size; an hour of an event's waiting assumed, 0.05 to 2): the
droplet's sync period to one minute is free and in every answer; the brain's poll period is the
trade (figures in the README). The share of apply runs that call the model was first taken as
constant across poll periods with a wide range (0.12 to 0.29 a run), and the best poll period
depended on it. Checked the same day against the token log joined to the runs
(`home_projects_extract.py` takes a fifth argument: one row per run with the events it took): 26
of 43 runs of one event called the model and 35 of 59 runs of several, so the share does not
depend on the batch; the range became 0.16 to 0.22 and the answer no longer depends on it. Runs
a day: 7.3 measured against 109 busy five-minute windows in 14 days (7.8); the difference is the
briefing folding in what waits at 07:07, which the model leaves out. A limit ("no slower than") is an input (`constraints`, as in optimize). Open: advise takes
one benefit metric.

### The advice handed to the system's own developers (2026-12-25)

The user asked for the analysis to go to the home-projects development session, for it to decide
what to change, and for the result of any change to be tested against the simulation. Sent; filed
there as issue 417. State on 2026-12-25: nothing changed yet; the droplet's sync timer is installed
by Ansible and waits for the user's go-ahead; the brain's poll period stays at five minutes.

To do when a go-live time arrives: record the prediction (mean wait from a brain push to the
droplet's pull about 2.5 min before, about 0.5 min after; apply runs a day, model runs a day and
the brain's pickup wait unchanged) and check it a week later with
`examples/home_projects_sync_delay.py` on the droplet's sync-log lines (asked of that session; the
script has only been tried on a made-up line) and `examples/home_projects_extract.py`.

From 2026-12-26 the five-minute poll may start a morning briefing that failed to launch at 07:07
(until 11:00; the system's ADR-121). Those runs hold the run lock; they are marked in the system's
cron log and are to be left out of pickup-wait comparisons.

### Changes from the cold-drive agent round on the ledger, value by lateness and advise (2026-12-25)

Round 12: a fresh agent with the README and the command line only. Every hand figure matched
where a feature applied (ledger amounts exact; cliff and slope exact on known latencies and
within 0.1% on M/M/1; advise's extra cost, gain, per-item price and break-even within 0.3% on
M/M/c). What it found (`tests/test_agent_round_advise.py`):

| Found | Changed |
|---|---|
| A value by lateness was not taken as pricing the benefit when no item was in time now (the test was "is there revenue now") | priced is read from the costs: an item with a value or a price for its time |
| A setting that costs less and does the same was never reported | it is worth doing whatever the benefit is worth; the report says "stays at" |
| A Sink's `per_item` came to nothing | a Sink is paid for what it receives |
| The same benefit at the same cost was called better (a difference in the seventh figure) | a benefit within a thousandth of now's is the same |
| `--per "0 s"`, `--per "1 y"` (a traceback), `--tolerance 50` and `-1`, a misspelt `--count` | each refused, saying what is expected |
| `per_minute` beside `per_hour` silently kept one; `low` without `high` was dropped; the unknown-amount error did not list the by-the-minute names | refused: given twice; a range has both ends; the names are listed |
| `--no-ranges` said no amount carries a range | says it was asked not to check |
| A random draw of 2 from a space of 4 missed the free change without saying so | the report says how many settings were tried, and that a setting not drawn is not in it |
| Per-item prices and break-evens carried no currency; "the step saves -21,600"; "Now: 21,600" unlabelled beside a net; "steps above are for someone to judge" with no steps | currency on each; no sign on a saving; the cost metric and "net" are named; the sentence follows the steps |
| A setting both cheaper and better than now showed only as a step down from the pick | "Or, cheaper still and also no worse than now" under the pick |
| A range given by the minute shows by the hour; `note` only in the JSON; `in_time` had the unit money | the range names its amount (`holding_per_hour 30 to 120`); notes are listed under the table; `in_time` is a share |
| `advise` had no `--override` | added |

Found by rerunning the home-projects advice on the model before and after its refit: the first step
cost 7.06 on one and 10.59 on the other, from three replications each. A step now carries the 95%
interval of its cost and of its gain over the paired replications, and the report says a step
smaller than its ± is not settled.

Not changed: a misspelt item kind in `costs` is a validation warning, not an error (a kind may be
made only in some runs); `--override costs...per_hour.amount=70` is refused (the amount is
overridden at `...per_hour`); the item count in a step is the dearer setting's.

### Cost (2026-12-24, second of the four directions)

ANA-7: `proxim/costing.py`, `tests/test_costing.py`. A model's `costs:` section prices the run
after it has finished, from the statistics already collected: server-hours provided (a Server's
hours on shift), server-hours busy, items served, items completed and item-hours in the system
(the time integral of work in progress). `Results.cost`, a Cost section in the report, `cost.*`
metrics, `--override costs....`, MCP `set_costs` and a `cost` block in a run's summary. Checked
by hand on a batch, and against M/M/c theory through the optimizer (two servers at 86.7 an hour
against three at 110.9, within 5%). Decisions made without the user:

- Costs are a section of the model, not parameters of components: every component type and
  every resource can be priced without touching its class, and a model without the section
  is untouched.
- Amounts are plain numbers with one currency label; there is no money unit.
- `per_hour` on a Server that draws on a shared resource is refused: the resource is priced.

Not built: prices carried by library specs (a hosted runner's price per minute), a cost per
dropped or failed item, overtime rates by shift, costs that depend on an item's attributes.

### Items that give up (2026-12-24)

Left open by the cost round: a kiosk's customers were held overnight and charged for it. CMP-12:
`patience` (each item timed from the moment it joins the queue; `PortQueue.remove`) and
`at_closing: clear`. Checked by hand, and against the one-server queue with impatient customers
(equal rates: a share of 1/e gives up; the model gives it within 0.015). An item that gives up
with nothing connected to `left` leaves the model without counting as completed.

Added the same day: balking (`balk_at`: the arrival counts those already waiting, not one a free
server is about to take; `balked` is reported apart and kept out of `left_wait`), checked against
Erlang B (two servers, 1.5 erlangs, no waiting room: 0.3103) and M/M/1/3 (0.1734), both within
0.012; and `per_left` in `costs.components`, the price of each item a Server lost. Patience and
balking while waiting for a shared resource were added on 2026-12-25 (`balk_at` counts the items
waiting at that Server; Erlang B again within 0.012 on a shared resource of two).

### Cold-drive round on giving up, balking and conditional steps (2026-12-24)

An agent with the README and the CLI only. Seven of eight hand-worked checks matched at once
(patience, cost with `per_left`, balking, clearing at closing, the three paths of a conditional
pipeline, a `choice` mix on two runners, a call centre's best staffing found the same by
`experiment` and `optimize`); the eighth was the tie below. No crash.

| Friction | Change |
|---|---|
| Items that left earned their `value` and counted as completed when `left` led to a Sink, and pulled the latency down | An item that left carries a mark until a Server serves it; a Sink counts a marked item as `items.<kind>.left`, not completed. |
| `left_share` left out the items still waiting (3 of 12 gone read 50%) | Of everything the queue accepted; `arrived` is reported. |
| `patience`/`balk_at` on a shared-resource Server, `at_closing` without shifts: only `validate` said they do nothing | The run report's warnings say it too (`setting_ignored`). |
| Negative `patience`, negative or fractional `balk_at` ran | Refused. `per_left` where nothing can leave is a validation error. |
| With `balk_at: 0` an arrival at the instant a server came free was turned away | The arrival decides when the instant is over, by the items ahead of it. |
| `wen:` on a step was ignored; `when: {chnge: code}` skipped the step for every job silently | Unknown step keys are refused with a suggestion; `validate` warns of a `when` on an attribute or value no component sets. |
| README never showed how to wire a Pipeline | "A job made of steps", with the step keys. |
| A Pipeline fed a fixed `count` was refused without a duration | Steps coming home to `done` are not a loop: such a model runs to its end. |
| Three paths tied and one was named "most common" | The report says how many others are as common. |
| `validate` took no `--override` | It does. |

Not changed: the job-level "wait" of a Pipeline job is 0 (its steps' waits are in the step table;
the README says so); `when: {}` is allowed (always runs).

### A public project's CI: CPython (2026-12-24, fourth of the four directions)

The user asked whether complex public GitHub Actions projects could be analysed. They can: the
runs and jobs of any public repository are readable through `gh api` (GET only; 5,000 requests
an hour with the user's own login). Ten projects were surveyed (uv, PyTorch, Airflow, Home
Assistant, CPython, Next.js, Rust, Node, pandas, Grafana); CPython's "Tests" workflow was taken
first: 53 jobs a run, 676 runner-minutes, 34 minutes to green. pandas "Unit Tests" (36 jobs, 741
runner-minutes) and uv "CI" (64 jobs over three runner providers) are the next candidates.

`examples/cpython_ci.yaml`, `examples/library/cpython-ci/` (specs proposed from 300 runs and
12,056 jobs), `examples/cpython_ci_fetch.py`, and a test that holds the model to the measured
numbers. The raw history is not in the repository. Results and the comparison with the
measurements are in the README. Found and fixed on the way, each with a test:

| Found | Change |
|---|---|
| A Pipeline run whose step failed while sibling steps were in flight never left: the stragglers were drained and nothing looked again. A third of the runs stayed in the pipeline for ever (WIP 293 where 5 is right). In the code since failures were added; the earlier CI model's steps were in sequence | The last straggler home lets the run go. |
| A job kept from an earlier attempt of a re-run has the re-run's `created_at` and its own earlier start: 96 "waits" of minus one to minus fourteen hours | Such a job has no wait; `waits_unknown` counts them. |
| A job of a reusable workflow is named "Caller / job"; `propose` took the slash for a job's step and made no wait spec | Jobs and steps are told apart by the importer's own record kind. |
| No way to get a Pipeline whose steps are a run's jobs from `propose` | `--jobs-as-steps`. |

Decisions made without the user: failure rates are scaled by 0.24 so that runs go green as often
as they did, because failures come together and the model fails each job on its own; the macOS
pool (41) is fitted to the mean wait; prices are GitHub's list prices read on the day.

Not modelled: runs that run only some of the jobs (docs-only changes, CIFuzz on some paths),
cancelled runs (one in ten), the organisation's other workflows on the same runners, correlated
failures.

### A second public project's CI: uv (2026-12-24)

Asked for under "continue": astral-sh/uv `ci.yml`, 294 runs and 23,893 jobs (GET only; three runs
GitHub would not list were left out). What made it worth a second model: a first job that decides
which of 215 jobs run, reusable workflows, runners from four providers, 43% of runs cancelled.

| Needed | Built |
|---|---|
| Jobs that run only for some kinds of change | CMP-6 `when` on a step; the kind is a Source attribute drawn by `choice`. Four kinds found from how many jobs ran (56 / 122 / 150 / 20); a step runs for a kind when it ran in half of that kind's runs. |
| A failed job stops only what needed it | CMP-6 `on_failure: continue` (default `stop`, as before); steps not run for that reason are counted `not_run`. With `stop` the model used 156 runner-minutes a run where 162 were measured; with `continue`, 163. |
| Waits at GitHub's standard macOS and Windows runners | Two shared resources (5 and 55, the most ever seen at once). A Server on a shared resource reported a wait of 0: it now reports the wait for the resource (RES). |
| Dependencies among 215 jobs | The workflow's `needs` between callers; inside a reusable workflow, inferred from the history (created only after the other finished, nine runs in ten). |

Checked against the history (six replications): median time to all jobs done 19.9 min (19.1
measured), p90 23.5 (26.2), 74% green (73%), 160 runner-minutes a run (162). Findings are in the README. Not
reproduced: the size of Monday's pile-up (a third to a half of the measured waiting; the limits
are shared with repositories this history does not show); cancelled runs; jobs that ran in some
runs of a kind and not others (the bench and review jobs ran in 80% of `code` runs and are modelled
as always). Prices are not modelled (three providers): costs count runner-minutes. The raw
history stays out of the repository; the fitted specs (216 files, 0.9 MB) are in.

### A newer job replaces the one running, and a cold-drive round on failing steps (2026-12-24)

CMP-6 `supersede_by: <attribute>` on a Pipeline: a job arriving with the same value as one still
running cancels it (a CI run cancelled by a newer push; 108 of uv's 126 cancelled runs were
followed within two minutes by a push to the same branch). The older job's waiting steps leave
their queues, steps in service stop where they are on a plain, gated or shared-resource Server
(`withdrawn`, `withdrawn_work`; the time stays spent and priced), and the job leaves by
`superseded` or is counted as left. Tests: `tests/test_pipeline.py` (`test_cmp6_a_newer_job…`
and the six after it).

Checked on uv's history with nothing fitted (all 294 runs replayed at their real times and
branches): 126 runs cancelled (126 measured), half within 303 s (368 s); 34,946 runner-minutes
in four days (35,302), 8,636 of them in cancelled runs (8,234). With no cancelling the same
pushes use 43,034. Monday's macOS waiting is not explained by the cancelled runs (14.3 h
modelled, 43.6 h measured).

CMP-6 `chance` on a step: it runs for that share of the jobs it would otherwise run for
(`tests/test_pipeline.py`). Both CI models were rebuilt with it. CPython now has three kinds
of run (full 81%, maintenance branch 11%, docs only 8%), `when`, `chance` and `on_failure:
continue`: p50 33.0 min (33.1 measured), p90 37.9 (38.0), 90% green (90%), 8.96 USD a run
(9.15); its macOS wait is no longer fitted (23 s against 51 s, with the pool at the 40 seen at
once). uv: p50 19.3 (19.1), p90 23.4 (26.2), 73% green (73%), 154 runner-minutes (162: fitted
durations average 2% low, and a job left out after a failure is also counted in its chance).

The agent (README and CLI only) worked five tasks by hand first: `on_failure` stop and continue,
a `when` step, two steps on a shared lock, the uv example, and deliberate mistakes. Every hand
figure matched. Tests in `tests/test_agent_round_supersede.py`.

| Found | Change |
|---|---|
| `on_failure` was described only in the uv story | README "A job made of steps" gives both values, the default, and that under `stop` steps already out finish first. |
| `not_run` existed only under `continue`; the Critical path table had no such column | Counted under `stop` too; the table gains "not run". |
| Critical-path shares are of successful jobs, unsaid | The report says so when jobs failed. |
| The README's uv figures were from one seed and did not match the documented command | The table is now the mean of six replications of the command it prints (19.9 min, 23.5, 74%, 160), with the spread. |
| No way to switch a step off; "without the bench jobs" did not say how | Step key `skip: true`, and `--override <pipeline>.steps.<step>.skip=true`; the README gives the command. |
| `metrics` printed a count as `1.123e+04` | Numbers from ten thousand up are printed in full. |
| A dependency cycle did not name its steps; a bad `failure` gave neither value nor range | Both do. |
| A step attribute naming no output of a `by_attr` FanOut went to the default in silence | `validate` warns, naming the step, the value and where the items go. |
| A Server on a shared resource showed "queue max 1" with no wait | An item that takes a free unit at once is not counted as waiting. |
| Per-step run counts only under `duration.count` | `steps.<step>.runs`. |

Not changed: a counted resource of capacity 1 is reported as `exclusive` (they are the same
thing); `validate` exits 1 for an invalid model and 2 for one it cannot load.

### Cold-drive round on replaced jobs and `chance` (2026-12-25)

An agent with the README and the CLI only. Every hand figure matched: three deterministic
cases of `supersede_by` (a pool of ten, a pool of one with steps taken from the queue, two
Servers on a shared resource), a random one (4 branches, a push a minute, 120 s runs: 0.3935 of
runs replaced by theory, 0.3931 run; 94.43 s of server time a push, 94.57), the cost of the
time spent on replaced jobs, `chance` alone and with `when`, `skip`, `failure` and both
`on_failure` modes, and the CPython example against its README. Tests in
`tests/test_agent_round_supersede.py` (second half).

| Found | Change |
|---|---|
| The run report said nothing of replaced jobs | A "Jobs replaced by a newer one" table: how many, their share, how far in, steps called back, and the time servers had spent on them. |
| A misspelt `supersede_by` passed `validate` when the Source replays a list | Attributes of a replayed list are read, for `supersede_by` and for `when`. |
| `superseded_after` and `withdrawn_work` had no unit | Times. |
| `jobs_superseded` was absent with `supersede_by` off, so a scenario without it had no figure to compare | Always reported, 0 when nothing replaces. |
| A Sink on `superseded` listed replaced jobs as completed | A Sink counts items that arrive unserved (replaced, gave up) as `unserved`, not `completed`, and they are no row of the Items table; its own latency still covers them. |
| The note on skipped steps named only `when` | It names `chance` and `skip` too. |
| `runs` and `cancelled` of a step, `per_busy_minute` on a resource, and which metric the CPython table's macOS wait is, were not in the README | Added. The CPython daily cost is corrected to about 1,600 USD for 180 runs (six seeds, not one). |

Not changed: a Server on a shared resource reports as utilization the share of time it was not
idle (the slots are the resource's); diagrams do not show `supersede_by` or `chance`.

### The whole loop on the home-projects poller (2026-12-25)

Asked for on a step back: "simulate any complex system, with the settings to snap in simulated
parts and real parts, so the AI can test and optimize without affecting production". One run of
that, by the session tools alone, on the user's running system, read only
(`examples/home_projects_loop.py`; the figures are in the README).

| Step | What happened | Changed in proxim |
|---|---|---|
| Measure | The script that had extracted the first month's timings was not in the repository | `examples/home_projects_extract.py` (git history only; reproduces the committed data: 221 apply runs, the same three long pickups) |
| Test | The model built on the earlier month against the following week: poller wait within 10%, two components drifted | - |
| Calibrate | 24 random trials on two factors put the apply run at 1.78 times where 1.35 was measured: one target could not be fitted and its error drowned the other | VAL-2: `calibrate` refines after the search (coordinate steps on the same seeds; `refine` on `optimize` too), and names a factor that ended at the edge of its range with targets still off, pointing to `propose` |
| Refit | Proposed the two components again from the week and set them: error 255% to 5% | - |
| Real part | The HTTPS hop made real (60 GETs of a health endpoint): no end-to-end difference | `examples/real_https_probe.py`: a real part with a budget of real calls |
| Tune | Sensitivity names the two timer periods; a table of periods against latency and looks a day | - |
| Price | Nothing could price a look | `costs.components.<poller>.per_tick` |

Tests: `tests/test_examples.py` (`test_the_loop_on_a_real_system…`), `tests/test_costing.py`
(`test_cost_a_poller…`, `test_val2_calibration_closes_in…`). Open: the measured figures carry no
interval (26 runs in the week); nothing was changed on the real system, so no prediction has been
checked against a change.

### A CI history's pushes as a replay (2026-12-25)

IMP-1: `import github_actions` reads the fetch script's whole output. Jobs that were skipped or
cancelled are left out of the durations (a skipped job has none; a cancelled one's says when the
run was cancelled) and counted in the metadata. The workflow runs are kept, and `proxim
measurements run.json --replay run` prints them as a Source's `replay` list: `at`, `jobs` (how
many ran), `branch`, `event`, `conclusion`, and `pr` for a pull request's run, so that
`supersede_by: pr` cancels pull-request runs alone. This is the path by which the uv
cancellation figures above can be repeated on any repository. Tests: `tests/test_importers.py`
(`test_imp1_skipped_and_cancelled…`, `test_imp1_the_pushes_of_a_history…`).

### Changes from the cold-drive agent round on costs (2026-12-24)

A fresh agent: a kiosk optimized for net income, three deterministic models priced on paper first
(every figure matched), the CI pipeline priced by runner minute, costs through every command and
MCP, and deliberate mistakes. Tests in `tests/test_costing.py` (`test_round_*`).

| Found | Change |
|---|---|
| `optimize --constraints` with a bound like `"1 min"` ended in a traceback | A bound takes the metric's unit; one that is not a number is refused in a line. The table names the objective, its direction, and for an infeasible trial the constraint that failed and by how much. |
| A top-level `cost:` was silently ignored | An unknown section of a model is refused with the nearest name. |
| A priced item kind that nothing makes ran to a zero | `validate` warns, with the nearest kind. |
| `set_parameter` / `--override` of a cost on a missing component left an invalid model | Refused at the override. `cost.…` for `costs.…` is named. |
| A Sink could be paid by the hour; a Server on a shared resource showed server-hours | A Source or Sink takes `per_item` only; hours are blank where a component has no servers of its own. |
| Per-minute billing had no key, and `per_minute` was answered with "did you mean per_item" | `per_minute`, `per_busy_minute` (kept by the hour). |
| Holding could not be limited to waiting | `waiting_per_hour`: the time completed items spent in queues. |
| `cost.items.*` and `cost.components.*.items` were missing from metric listings | Listed. Cost metrics have the dimension money (two decimals everywhere), hours figures hours. |
| "relative" had the wrong sign with a negative baseline (net income often is) | Relative to the baseline's size. |
| `experiment` printed a per-hour cost of a queue that never settles without a word | The report names scenarios that are not in a steady state. |
| `compare --map` with a mistyped metric blamed the number | The metric is named, with its neighbours. |
| Errors began `None:`; Source `hours` errors spoke of shifts; `shifts` on a Source had no hint | Reworded; unknown parameters get the nearest name (`hours` for `shifts` and the reverse). |
| A 168-weight profile was labelled "24 h profile" | "weekly profile, peak tue 09:00"; `types -v` says 24 or 168. |
| "per hour" did not say which hours; "per completed item" not which items | The Cost table says so, and that totals grow with the run. |
| The `{expr: ...}` objective syntax was undocumented on the CLI | README, and the error shows the form. |

Not changed: money carries its currency in the `run` report and above an experiment's table of
money (added later), not in `compare` or `optimize`; `compare` needs a run file even
when every map is a number; `sensitivity` has no "nothing random" note; the diagram shows no costs;
no customers leaving a queue at closing (the agent's kiosk charged holding for 34 customers held
overnight; `held_over` counts them); a job's minutes cannot be rounded up to whole minutes; a
negative `value` is allowed (documented).

### The open list closed (2026-12-24, third of the four directions)

| Was open | Now |
|---|---|
| The experiment runner forked its workers from a process that might have threads (a server, a live view, a pytest-xdist worker), where a forked child can inherit a held lock | With other Python threads alive, or where fork does not exist, the runs go to fresh processes (`python -m proxim._worker`, jobs and results pickled over pipes). A job that cannot cross (a callable in the model, a component type only this process knows) or that fails over there is run in this process instead, so a real error is raised here. Without threads the fork stays: it is quicker. The fork warning is now an error in the test suite. Suite: 20 to 24 s on eight workers (was 19), 103 s serial. `tests/test_runner.py`. |
| Replications of a model with nothing random were all run | The first seed of each scenario is run; when it drew nothing at random (and timed no real code, and was not stopped by the clock) its result stands for the other seeds (`stands_for_seed`), and the experiment report says so. |
| `experiment` gave no note for a batch run longer than its work | The report carries the notes a single `run` prints about a run that outlasted its work, was stopped early, or cut a replay short, per scenario. |
| `compare` could not set a batch's finishing time against a measured total | `--map last_completion=18.8s` (metric_map `{path: number}`): a number measured by hand is the measured side. The suite by test: 18.57 s against 18.8 s, -1.2%. |
| `import csv` printed a block per component | The readable form shows the first 12 components and says how many more; `--format json` and `proxim measurements` have them all. Messages that list measured components name 12 and count the rest (one was 30,000 characters). |

Still open: a plain queue costs about 21 us an item.

### Changes from the cold-drive agent round on replay, progress and `--max-wall` (2026-12-23)

A fresh agent took the per-test timings to finishing times on 1, 4 and 8 workers through the
CLI alone (80.8 s, 22.3 s, 12.6 s before startup; 12.6 + 6 s is the README's 18.6 s), tried
hand-made replay lists, long runs and `compare`. 18 points; tests in
`tests/test_agent_round_replay.py`.

| Finding | Change |
|---|---|
| The WIP mean of a kind whose first item arrived late was averaged from that arrival (1 instead of 0.004) | The level is counted from the start of the statistics. A wrong number, in every report since the first version. |
| After `--max-wall` stopped a `diagram` run, the next line said "ran ...: duration 10 min" and the picture carried no mark | The line says how far it got and why; the title of every export says "run stopped early at t = ... of ...". |
| A finite replay model would not run without `--duration` or `--items`; the error spoke of `run()` and a predicate | A model whose Sources all have `count` or `replay`, with no loop, runs until its last item is done. The error for any other model names the three options. |
| The finishing time had no name | `last_completion` in the results, the Run table, `metrics` and metric paths (a time); `end_time` is a metric path too. A run that outlasts its work says its rates are averaged over idle time. |
| A batch got a stability error for keeping its workers busy | An info note for a fixed batch, as for a closed loop. |
| `compare` told a model with nothing random in it to try other seeds | The results count the random streams drawn from; at none, the warning says the numbers are exact for the items given. |
| Equal small values were "negligible", with a warning; `-0.0%` | Under 0.5% apart is an error of 0.0%, in the score. |
| `import csv` dropped the `run` and `test` columns without a word, so `--replay` gave three batches named by file and `--replay component` a mean per file that looked like a batch | `--column ROLE=COLUMN` (component may join several), `--where COLUMN=VALUE`, a note of the columns not used, and `--replay component` says its work is a mean. |
| A misspelled replay key (`At`, `wrok`, `prioirty`) became an item attribute | Refused with the field it resembles; `attrs:` holds real attributes of such names. |
| A wall-time stop showed in the report only as `wall_time` in a table | A warning with the share of the planned run covered. |
| A replay list longer than the run | A warning with the number of items that never arrived. |
| `--log FILE` at the default level wrote an empty file | A note that items are logged at `--log-level trace`. |
| `diagram --max-wall` without a run was accepted in silence | A note. |
| Wording: a mapping for `replay`, "is not a dimensionless", "1 items", "about 1.138 h more", `metric_map` before `--map` | Each reworded; the estimate has two figures. |

Not changed: `compare` cannot set a batch's finishing time against a measured total (there is
no measured fact to map it to; the example compares by hand); `priority` into a FIFO queue
gives no warning (the README now says what it needs); `count` with `replay` cuts the list
short by design (documented); the trace log does not carry a replay item's `name`;
a ready-made model from `measurements --replay`. (Done later the same night, with a test and
`examples/test_suite_by_test.yaml`: a model file's `replay` may be `{csv: FILE, columns, where,
by}` or `{run: FILE, by}`, read relative to the model file.)

The same path through the MCP tools, with a test: `import_measurements` for a csv said
`options {columns: ...}` renamed columns but passed the option on as an argument that did not
exist (a TypeError since it was written). It now takes `columns` and `where` and refuses
anything else; `replay_items` is a tool; `run` finishes a fixed batch with no duration and its
summary has `last_completion`.

### Changes from the second cold-drive agent round on batch models (2026-12-23)

A fresh agent modelled a print shop's night of 12 jobs, rush and normal, on 1 to 3 printers,
through the CLI and through `Session`, and checked four cases by hand: all four matched to the
digit. 18 points; tests in `tests/test_agent_round_replay.py`.

| Finding | Change |
|---|---|
| With a priority queue, the job listed first was taken by an idle printer before the rush jobs of the same instant had landed, so "rush first" depended on list order (rush mean 58 min instead of 13) | A queue that chooses (priority, lifo, random) picks one zero-delay step later, among everything that arrived at that instant. First come, first served is untouched (golden digest unchanged). A wrong result since the first version. |
| `experiment`, `sensitivity`, `optimize`, `diagram --animate` and the Session's tools refused a fixed batch without a duration ("RunConfig needs ...") | They run it to its end, as `run` does. A model that never runs out is told which Source has neither `count` nor `replay`. |
| A csv's `kind` column of the jobs' own classes was stored and then dropped | Values other than service, wait, arrival and step become the replay items' kinds; the column is listed in the metadata. CSV times may carry units. |
| The diagram labelled a replay Source `interarrival: 0 s` | `replay: 12 items, 3.533 h of work`. |
| `sensitivity` on identical replications leaked a scipy warning | The paired test is skipped when the differences do not vary. |
| "percentiles are unreliable below 30" on every batch | Not said of a list worked to its end with nothing drawn at random. |
| `add_component` refused `replay: {csv: ...}`; `validate_against_measurements` given a model id said only "unknown result_id" | The file form works there (read from the working directory); the message says to run the model first. |
| The README had no whole model file near the replay text | A print-shop batch in full, with the priority queue. |

Done the next day, each with a test: `items.<kind>.wait` is the time an item of that kind
spent in queues along its way (a metric path, and `wait mean` in the report beside a new `max`
column of latency); the Bottlenecks table says "busy throughout (a batch)" or "(a closed
loop)"; a comparison whose replications all gave the same numbers is marked exact, with no
p-value; `optimize` prints a time objective as a time; `compare --map
components.w.service.mean=*:duration:mean` sets a metric against every record of the run.

Not changed: throughput and utilization of a batch run with a duration longer than its work
are diluted in `experiment` without the note `run` gives; replications of a model with nothing
random are still run; `compare` cannot set a batch's finishing time against a measured total;
`import csv` prints a summary block per component, long for a run of single-record components.

### Depth sweep under blktrace (2026-12-22)

Seven more captures of the same disk: fio random 4 KiB direct reads (libaio, two seconds each) at
depths 1, 2, 4, 8, 16, 32 and 64; 4.5 million blkparse lines, none skipped.

| depth | requests: blktrace / fio | IOPS: blktrace / fio | time in device mean | p95 | queue wait | outside the device |
|---|---|---|---|---|---|---|
| 1 | 11,313 / 11,313 | 5,657 / 5,654 | 154 us | 171 us | 2.3 us | 9 us |
| 2 | 22,342 / 22,342 | 11,171 / 11,165 | 159 us | 171 us | 1.9 us | 10 us |
| 4 | 42,393 / 42,393 | 21,198 / 21,186 | 163 us | 229 us | 1.7 us | 17 us |
| 8 | 86,682 / 86,682 | 43,343 / 43,319 | 155 us | 198 us | 1.5 us | 22 us |
| 16 | 132,607 / 132,608 | 66,280 / 66,271 | 205 us | 342 us | 1.4 us | 30 us |
| 32 | 203,370 / 203,368 | 101,666 / 101,633 | 271 us | 503 us | 1.2 us | 38 us |
| 64 | 240,744 / 240,744 | 120,283 / 120,192 | 465 us | 1,315 us | 1.2 us | 62 us |

The device takes every request at once at every depth (queue wait stays near 1 us, peak in flight
equals the depth), so the load dependence is inside it: flat to depth 8, then rising about 5 us
per request in flight. `examples/disk_depth_sweep.py` models that with `load_factor` reading
`state.busy` and a Delay for the time outside; fitted on depths 4, 16 and 64 it predicts 2, 8 and
32 within 6.0% on IOPS and 7.0% on time in the device (the largest miss is depth 32).

What the sweep showed in the importer, fixed with a test:

| Seen | Change |
|---|---|
| fio pages itself in with a burst of about 80 readahead reads before the job and a few more as it exits. They stretched the rate window (IOPS 13% under fio's at depths 1 to 4) and made the depth-1 job look like depth 11 | Requests at either end, up to 1% of the total, that an idle stretch of over 1% of the window separates from the steady run are left out of the rate and of `queue_depth`; `outside_window` counts them and `peak_in_flight` still includes them. A cache flush in flight is not idle, so a job stalled on fsync is still averaged over all of it. All thirteen job directions of both capture sets are within 0.1% of fio. |

The requests counted above are those within the window. The captures stay out of the repository;
the summary per depth and the depth-1 times are in `examples/data/disk_blktrace_sweep.json`.

### First look in a real browser (2026-12-22)

Until now the pictures had been checked as text and in jsdom. Headless Chrome (the Windows
install, driven from WSL: `chrome.exe --headless=new --screenshot`) rendered the static SVGs,
the HTML replay and the live page served by `proxim live`. The replay and the live page run
without script errors: the clock advances, tokens move, counters update, and the live run
starts when the browser connects and ends with its summary. (Headless Chrome fires
`requestAnimationFrame` once under `--virtual-time-budget`, so the replay was driven with a
timer in place of it; the page's own code was otherwise unchanged.) Seeing the pictures showed
four drawing flaws that no text check had, each fixed with a test:

| Seen | Change |
|---|---|
| A forward edge that passes over columns (CI `pipeline -> done`) was drawn straight through the boxes between, over their text | Such an edge takes a lane above its row (`Edge.lane`); the row moves down to make room; the Excalidraw export follows the same lane. |
| In-service tokens sat on top of the waiting/in-service counter in a node's corner | Tokens sit to the left of the counter. |
| Two edges out of one node crossed (`brain_run`: `failed` above `out`, leading to the lower and upper node) | Ports are ordered down the side by the height of what they connect to, not by name. |
| The Poller icon ran into the component name | The name starts further right for that icon. |

Also from this round: `compare` called a simulated 0 against a measured wait p50 of 2 us
"-100%" and let it dominate the score of a model whose mean wait was within 8%. A statistic
that is, with its prediction, under 2% of the component's measured mean is now marked
`negligible` and left out of the score (VAL-1), with a warning.

Later the same day the live page's buttons were clicked in headless Chrome (a scratch proxy
in front of `proxim live` injected a script that clicks on the Nth stream message, since
Chrome's virtual clock stands still while the event stream is open): Stop run stopped the run
(`stopped` at t = 10 min), Pause view went to "Resume view (0 queued)" and back, and "Colour by
the run" recoloured the diagram with the run's utilization and notes, all without script
errors. One flaw: after a stop the button still read "Stopping…" beside the DONE badge; it now
reads "Stopped". The SMIL SVG was seen mid-replay with its progress bar and tokens in place.
What a person at a screen would still add: judging the motion itself (smoothness, speed
slider feel), which screenshots cannot.

### Software-in-the-loop (2026-12-22, use case stated in full)

| Item | Status |
|---|---|
| SIL-1 four implementation forms | Done. `tests/test_sil.py`: subprocess (persistent and per item, list or shell string), HTTP, `module:function`, callable. Exactly one must be given. |
| SIL-2 request/response contract | Done. Request `{component, seq, now, item{id, kind, created, priority, size, attrs, path}}`; response `attrs`, `duration`, `port`/`fail`, `drop`, `result`; non-dict kept as `attrs.result`. |
| SIL-3 timing | Done. `timing: auto|wall|reported|model`; reported durations keep runs deterministic (test pins a digest). |
| SIL-4 swap as override | Done. `Model.swap`, `with_overrides({name: {...}})`, `--swap`, scenario overrides; a Pipeline with a `failed` port swaps cleanly. |
| SIL-5 stub vs real | Done. `proxim.sil.swap_comparison`, `proxim swap-compare`, MCP `compare_swap`. On the loop model the template stub was +77% on `brain_run` service mean with no significant system-level change. |
| SIL-6 record and refit | Done. `record: file.csv`, `proxim import csv`, `calibrate --space brain_run.service_time=scale:0.2:2` took the stub from +66% to -14% on the recorded mean. |
| SIL-7 errors | Done. `on_error: raise|fail`, `timeout`; components gained a `finish()` hook so the subprocess is closed when the run ends. |
| SIL-8 hardware-in-the-loop | Done 2026-12-27 (`overlap`, `device`). |

### Changes from the cold-drive agent round on software-in-the-loop (2026-12-22)

A fresh agent drove the feature from the README alone (CLI, HTTP, python forms, MCP
Session, breakage cases) and reported 16 friction points; all are fixed with tests in
`tests/test_sil.py`.

| Finding | Change |
|---|---|
| A batch reached the real code as `size 0, attrs {}`; the work it carried was invisible | The request lists the batch's `children` (id, kind, size, attrs, created) and `count`; integral numbers are integers. |
| The swap silently dropped the stub's `resource` and `capacity` | An ExternalCall inherits them (`resource`, `capacity` as `concurrency`) unless the swap sets them, and holds the resource for the service time. |
| A saturated real component never appeared in bottlenecks or stability | ExternalCall reports `utilization`, `busy`, `throughput`; it ranks with the others. |
| The default report hid what the real code did | "Real code in the loop" section: implementation, calls, failed, dropped, errors, service and wall statistics, how calls were timed. MCP `run` summaries carry `real_code` and run warnings. |
| README used `python`, which many systems lack | `python3` in README and template; a command that cannot start says so and suggests an absolute path or `python3`. |
| swap-compare's "model error" and count rows were unexplained; totals were not labelled | Definition printed; totals shown with per-run figures; the stub's failures and drops next to the real code's; wall mean and max of real calls. |
| No verdict on whether the system changed | `significant` column and a verdict line, including "too few replications to resolve". |
| `record:` CSV had no seed column and appended silently | `seed` column; the CLI notes when the file already holds rows. |
| `calibrate` could not say the residual was structural | When a scale leaves a metric more than 25% off, the output says a scale keeps the stub's shape and points at `proxim propose` or a distribution replacement. |
| `python:` form gets an Item, not the request; import error silent on PYTHONPATH | Documented; callables with two parameters get `(item, request)`; the import error names the cwd and PYTHONPATH. |
| `timing: auto` without a reported duration made the real code free | Run warning `wall_clock_timing` when wall-timed calls average under 10 ms; report shows how calls were timed. |
| Exit code `None` on a mid-run crash | The process is waited on before reporting; message points at its stderr. |
| Swapping a Source produced nothing silently | Rejected: a replacement with inputs must be fed, and connections must fit its ports. |
| `--swap` only on `run`; a saved swapped model lost its library | `--swap` on experiment, sensitivity, optimize, compare, calibrate, metrics; `Model.save` rewrites relative `library:` paths for the new location. |
| Undocumented string form, dotted names, timeout semantics; `wall` metrics without a unit; nested swap returned the raw dict | Documented; `wall` and `busy` are time metrics; `swap_component` returns the resolved component for dotted names too. |
| MCP `run` summary silent about the real component | `real_code` block in the summary. |

## 9. Decision log (2026-12-21)

| Topic | Decision |
|---|---|
| First vertical | CI/CD pipelines, with real data from the user's own pipelines |
| Fidelity | Pluggable per component; statistical first |
| Time | Virtual clock, optional wall-clock pacing, external adapters later |
| Users | Engineer via Python/YAML/CLI; AI agents via MCP; no GUI in v1 |
| Specs | Data files with provenance; behavior in code, parameters in data |
| Importers | GitHub/GitLab CI, fio+blktrace, iperf/ping, generic CSV |
| Outputs | Utilization/queues/waits, latency percentiles, bottlenecks+sensitivity, critical path |
| Optimization | Experiment framework and built-in optimizer, both in v1 |
| Scale | Hundreds of components, ~10M events per run |
| Hierarchy | Composite components in v1 |
| Resources | Exclusive, counted, processor-sharing, priority/preemption |
| Language | Python on SimPy; Rust (NeXosim) only on measured need |
| AI interface | MCP server as a first-class surface |
| AI loop | Tool runs experiments and search; agent reasons, recommends, closes loop with real-world measurements |
| Distributions | Full standard set, empirical, conditional on state |
| License | MIT |
| Name | proxim (procsim was taken on PyPI; "proxy of the real system", "proximate") |

### Decisions since (2026-12-22)

| Topic | Decision |
|---|---|
| First real target | The home-projects loop (phone, droplet, PC poller) was modelled before the CI/CD pipeline, because it is the system the user runs every day; CI/CD followed from the same repository's GitHub Actions history. Both now live under `examples/`. |
| Logs as input | Where the real system leaves timestamps (Actions runs, apply-status, event commits), the model is parameterized from those logs through the importers and `propose`, as empirical distributions with provenance, rather than from hand-written formulas. |
| Measured durations, not formulas | The brain pickup wait is compared with the poller's `batch_age`, the statistic the measurement actually captured, and calibrated on runs long enough for 30+ samples. |
| Next test of usefulness | After the loop and CI models, "find a busy system first": a saturated local disk (queue depths 1 to 128) to prove the tool on a system under load. Done; held-out depths predicted within 6% IOPS and 3% latency. |
| Agent-driven usability rounds | After each batch of features a fresh agent drives the tool (CLI and MCP) on a real model without help; every friction point becomes a fix with a test and a row in section 10. Three rounds so far (13 + 21 items after the first). |
| Software-in-the-loop | Stated in full on 2026-12-22 and promoted from the ENG-7 "May" to its own group (SIL-1..8); implemented the same day. |
| Private data | The home-projects repository stays private; only timing summaries, timestamps and (2026-12-25) cost per run from token totals cross into proxim files, never addresses, names, phone numbers or credentials. |
| Production systems | proxim reads the real systems (logs, health endpoints) and never changes them; a change to the poller or the droplet goes through a pull request in the home-projects repository, and the user applies it. |
| Overnight work | When asked to "keep busy overnight", work is committed and pushed as it lands, with a self-contained report in the morning and no check-ins in between. |
| Diagrams | Stated 2026-12-22: diagrams with bottleneck colouring, callouts, item and distribution icons, and an animation of items flowing, both to teach how a system works and to check the model is set up as intended. Promoted to requirement group VIS (section 5.13); implemented the same day. |

### A fast check on a slow poll (2026-12-26)

Asked by the home-projects session and then by the user: with a slower brain poll the Process now
button would wait as long as an event does; model a separate fast check for it.

| Finding | Change |
|---|---|
| A Poller had one schedule, so a request could not be seen sooner than an event | CMP-7 extended: `urgent_kinds` with `urgent_period` is a faster check between ticks that looks only for those kinds; when one is waiting it pays the overhead and releases everything waiting. Reports `urgent_ticks` and `urgent_ticks_with_items`. One without the other is an error (`tests/test_poller.py`). |
| The button had no item of its own in the home-projects model | `examples/home_projects_slower_poll.py` adds a request about once a day (an assumption: the tap rate is not measured) and reports the button's wait with and without a one-minute check at each poll period. The check is assumed to run apply-inbox for everything pending and to cost nothing when it finds no request. |
| The batching the system's developers deployed is not a slower poll: the poll still ticks every five minutes and holds events until the oldest is 30 minutes old | CMP-7 extended: `min_age`, a tick releases only once the oldest waiting item is that old; an urgent kind does not wait for it. |

### A prediction to check: the 30-minute event batch (recorded 2026-12-26, before any data after the change)

The home-projects session reported that production took the change at about 2026-12-26 00:40 EST
(their pull request 418): five-minute ticks, events held until the oldest is 1800 s old by commit
time, a Process now request run at the next tick, droplet sync still five minutes. Modelled as
`brain_poll.min_age: 1800` with `urgent_kinds: [request]`, `urgent_period: 300`
(`examples/home_projects_slower_poll.py`, 8 paired replications of 56 days):

| Quantity | Before (model) | After (model) | What to look for in the records |
|---|---|---|---|
| Apply runs a day | 8.9 | 5.4, a ratio of 0.61 (plus or minus 0.02) | 7.3 measured before, so about 4.5 after |
| Runs that call the model, a day | | | 4.5 measured before (12 to 25 December), so about 2.7 after if the share of runs calling the model stays at 60%; a smaller fall means the share rises with batch size |
| Events a run | 2.8 | 4.6 | |
| Event to phone, median and p90 | 6.5 and 9.3 min | 34.5 and 38.6 min | brain pickup wait of the oldest event: 30 to 35 min |
| Process now, median and p90 | 6.3 and 9.1 min | 6.3 and 9.2 min | unchanged |
| Spend per 30 days at list prices | 121 | 20.0 less (plus or minus 1.4) | about 16 less at the measured run count |

Leave out of pickup-wait comparisons the mornings whose cron log says "starting it (ADR-121)".
For comparison, a plain 30-minute poll in the model saves 14.7 with a median of 19.1 min: the hold
saves more because a run waits for the events that follow the first, and costs more waiting
because the first event always waits the full half hour.

The check is due after 2027-01-02, when the home-projects session sends a week of run times, event
counts, model runs per day and the mornings to leave out. The hold stays as deployed (reported by
that session on 2026-12-26 as the user's choice over a plain 30-minute schedule).

### Where the run count comes from, and three things asked for (2026-12-26)

The user asked for the three open items to be done: the briefing taking waiting events along, more
than one benefit in `advise`, and a range on measured figures. The first was meant to close a gap
(8.9 apply runs a day in the model, 7.3 in the last two weeks' records) and turned out not to be
its cause. What the records say, from replaying the real commit times of 4 to 24 December
(533 commits, 198 runs recorded) through the model:

| Finding | Change |
|---|---|
| The briefing takes along under one event a week (0.4 in those three weeks): it is not the gap | CMP-7: a Poller has a `flush` input and a `flushed` output (an item arriving there takes everything waiting as its children), and Unbatch a `carrier` output for the item that carried them. Tested; left out of the home-projects model, with a comment saying why. |
| A run takes every event committed up to its start (waits from commit to run start go down to 0 s), not only what was there at the tick: the model made 221 runs on those commits, the records 198 | CMP-7: `take_late`, what arrives during the overhead goes with the tick. With it and the real tick phase the model makes 207 (plus or minus 6), and one PC outage on 19 December merged five windows into one run. Set in `home-projects/brain-poll`. |
| The rest of the 8.9 against 7.3 was the fortnight, not the model: 21.7 commits a day then, 24.7 over the month, and runs follow five-minute windows with a commit (88, 60 and 49 runs against 88, 61 and 55 such windows in three weeks) | No scaling by 0.8 from now on: a check replays the week's own commit times through the model (the three-week replay above is the method) instead of comparing long-run averages. |
| Gaps drawn one by one lose the shape of a day: 9.2 runs a day where the same month's days replayed whole make 10.6 and the records have 10.1 to 10.4 windows a day | ENG: Source `replay_blocks` (a replay list cut into blocks, a block drawn at random for each period, without end). `home-projects/events-days` is 692 commit times over 28 whole days (`examples/home_projects_events.py` writes it); the model uses it. `describe_model` and the diagram summarize a long replay list. |
| `advise` reported one benefit; event wait, button wait and a percentile were put together by hand | EXP-9: `watch`, metrics reported beside the benefit for now, the no-regret change, every candidate and every step (`--watch` on the command line). They take no part in the sorting. |
| A week of real data is a few dozen samples and the comparison gave the measured figure as if exact | VAL-1: each compared statistic of samples (mean, p50, p90, p95, p99 of durations or waits, five samples or more) carries `measured_low`, `measured_high` (95%, by resampling, the same draw each time) and `within_measured`; `proxim compare` prints the range (`tests/test_measured_interval.py`). |

### The prediction for the 30-minute hold, revised before any data (2026-12-26)

The figures recorded above came from the model with gaps drawn one by one and without `take_late`.
With both corrected (`examples/home_projects_slower_poll.py`, 8 paired replications of 56 days):
apply runs fall to 0.53 of what they were (plus or minus 0.02; it was 0.61), events a run go from
2.5 to 4.7, the median event-to-phone time is 33.7 min (p90 38.7) with the droplet sync at five
minutes and 32.1 (p90 36.1) at one, and Process now is unchanged. Runs that call the model: 4.5 a
day measured before, about 2.4 after if the share stays at 60%. The check itself will replay the
week's own commit times with and without the hold and compare the runs made with the runs recorded.

### The droplet sync at one minute (went live 2026-12-26 11:31 EST, reported by the home-projects session)

Before, from the 57 sync-log lines of 15 to 22 December that session saved (timestamps and commit
ids only; `examples/home_projects_sync_delay.py`): 178 commits pulled in 56 pulls, the wait from
push to pull a median of 172 s and a 90th percentile of 269 s, with 7 waits over 310 s (cause not
looked into). The model's five-minute timer gives a median of about 150 s. Prediction for the week
after: a median near 30 s and a 90th percentile under 60 s; apply runs and pickup waits as the
hold predicts, untouched by this. The timer did not run from 22 December 14:49 EST to 26 December
11:27 EST (it was pulling only when the app was used), so the week of 21 to 26 December says
nothing about it.

### The CI of the home-projects system through the loop (2026-12-26)

Asked by the user: a second real system through the whole loop. Read only: the Actions run lists
and jobs of the repository through GET requests; nothing written to it.

| Step | What happened |
|---|---|
| Measure | 1,000 runs of each workflow (when, which event, how it ended, whether a push was the droplet's own: the yes or no only, not the commit message) and the last 100 `tests` and 400 `invariants` runs with their steps. |
| Test the model | Since 2026-12-23 01:58 UTC every job fails with no step run: the plan's Actions minutes had run out (the repository's ADR-117 already says so). The model as built (to 22 December) had no pull-request runs, about 7 `tests` runs a day in all, and a suite step of 229 s where it is now 255 s: 5.18 billed minutes a job against 5.93 recorded. |
| Refit | Triggers are the measured days of 6 to 25 December replayed whole (`home-projects-ci/triggers`, one item for each run with what started it); step specs proposed again from the last 50 jobs that ran; 3 s a job that no step accounts for. 5.75 billed minutes a job (3% under); 2,593 a month before the stop where the run lists give 2,635. |
| A real part | Not done: nothing in a CI run can be exercised without spending the minutes the question is about. |
| What to change | The cost is billed minutes against 2,000 a month. `examples/home_projects_ci_minutes.py`, 40 months for each option: as it was 2,593 (98% of months over); now, with taps skipping `invariants`, 1,795 (25% over); `tests` once instead of twice 1,152 or 1,205 (none over); `invariants` off ordinary pushes 1,358 (8% over). |

| Finding | Change |
|---|---|
| Hosted runners bill each job in whole minutes, and nothing in the costs could say so | ANA-7d: a Pipeline's `bill_by` (a job's running time, from its first step starting work to its last ending, rounded up to whole units; `billed_units`, `billed_time`) and the cost `per_billed_unit`, refused on anything but a Pipeline with a `bill_by` (`tests/test_billing.py`). |
| What to run is a choice between structures, and `advise` searches parameters | Each kind of trigger passes a switch (a Server with `failure` 0 or 1), so an option is a set of overrides and all options run the same months. |
| `advise` with one benefit calls dropping a whole workflow free when the benefit is the other workflow's count | Not changed: `watch` shows the other counts, but only the benefit and the cost decide. The CI question is answered by the table of options; a benefit that is several things at once stays open. |
| The work of December is not January's | Not settled: the months are drawn from 20 days of December, a month of heavy development. A quieter January will use less. |

### Several benefits at once in `advise` (2026-12-26)

Left open by the CI loop above: with one benefit, dropping a whole workflow was called free.

| Finding | Change |
|---|---|
| Only the benefit and the cost decided, whatever else was watched | EXP-9: a watched metric given as `{metric, better}` (`--watch METRIC=higher`) counts. `no_regret` leaves every counted metric no worse; `efficient` lists every setting that no other beats on cost, the benefit and all counted metrics, sorted by cost, each with `worse` and `better` against now; the report has the table. The ladders stay on the one benefit. |
| With a few replications a setting could beat another by chance in a metric it does not touch | One setting beats another only where the paired difference is beyond a thousandth and, with several replications, beyond its 95% interval. |
| The model as it is now is in the grid too (its own values, or a scale of 1) and was listed twice | It is listed once, as now. |

On the CI model: nothing is free, and the eight combinations of the three switches are listed with
what each gives up (`examples/home_projects_ci_minutes.py`).

### Changes from the cold-drive agent round on the Poller options, block replay, billing, counted metrics and measured ranges (2026-12-26)

Round 13: a fresh agent with the README and the command line only. Every hand figure matched on
correct input (take_late, min_age, the urgent check, flush and carrier, replay_blocks within 0.4%
of the expected count, billed units and their price exactly, advise's free change, ladder and
efficient list, the measured ranges). What it found (`tests/test_agent_round13.py`):

| Finding | Change |
|---|---|
| A Poller `urgent_period` or `period` of zero or less ran without end | Refused when the model is built, with `min_age` and `overhead` below zero; `urgent_kinds` without `urgent_period` (or the reverse) is refused then too, not at run time. |
| `advise` constraints given as a mapping or a string ended in a traceback; an entry with a misspelt bound or none did nothing | Constraints are checked first: a list of `{metric, min, max}`, each with a bound, no other keys, `min` not above `max`. |
| A job replaced by a newer one was not billed | Billed for the time it ran up to the moment it was replaced (from its first step starting work; if none had finished, from when the step a worker had was handed out). |
| A flush arriving during a tick's overhead took nothing | It takes everything waiting, and the tick releases what is left (nothing, if that was all). |
| `bill_by` of zero, below zero or a distribution was accepted | Refused: one length of time above zero. |
| `compare --map` with an unknown statistic or metric path gave a row of dashes | A warning names the statistics there are, or the nearest metric paths. |
| `validate` passed a `flush` without `flushed` and a `replay_blocks` of zero | The first is a validation error; the second is refused when the model is built, as is `replay_blocks` on a Source with no `replay` list. |
| The need for a duration with `replay_blocks` was explained as "has neither a count nor a replay list" | The message says the blocks are replayed without end. |
| `urgent_kinds` naming a kind nothing makes, and an `urgent_period` not shorter than `period`, passed in silence | Validation warnings (the first with the nearest kind). |
| A csv with a negative duration, or an end before its start, was imported | Refused with the row. |
| `per_billed_unit` on a Server said "give runners a bill_by" | It says to put it on the Pipeline whose jobs are billed. |
| `billed_time` had no unit and `billed_units` was labelled money; 0.024 printed as 0.02 | A time and a count; amounts under 1 keep three figures. |
| The efficient list said "nothing worse" of a setting that costs twice as much; the benefit or a repeated name was watched twice | The line says what it costs more or less; a name is watched once. |
| Not documented: how blocks are counted, what a flush does with nothing waiting, that the carrier needs its output connected, that batch statistics are for batch mode, that a check pays the overhead, when a measured figure has no range | Documented in the README. |

Not changed: a blank duration in a csv row is still counted as a record; `--watch =lower` gives the
unknown-metric message for an empty name; a quiet last block of a replay list cannot be said (the
list ends at its last item).

### A third-party system: Project NOMAD's knowledge-base indexing on the home server (2026-12-26)

Asked for by the user: an open-source project with many moving parts, running on their own
server. Read only: the code in `~/src/project-nomad`, and on the server the admin log, the
cgroup counters and `/proc` (no sudo, nothing changed, nothing started). The log was copied to
`~/ci-history/nomad/` and stays out of this repository; only timings are kept here.

What was measured (2026-12-21 00:17 to 2026-12-26 21:07 UTC, 135.7 h):

| Fact | Value |
|---|---|
| Batches of 50 entries done | 14,929 (110 an hour) |
| Sections embedded and stored | 2.08 million |
| Jobs at once | 2 (the queue's concurrency); files take turns, a batch waits 112 s on average for its next turn |
| Time a job spends per section | 0.30 s until about 650,000 are stored, then 0.26 s more for each further million; 0.67 s at 2.0 million |
| Time to read a batch from the ZIM | 0.8 s at the start, 10 s and more at 1.4 million stored |
| The data disk (one spinning disk holding the ZIMs and the vector store) | busy 87% of the time since boot; the system is stalled on I/O about 70% of the time; CPU idle 30 to 45% |
| Who reads it | the vector store: 340 reads a second in a 30 s sample, the indexer 1; the store keeps 3.1 GB of its 17 GB in memory and has re-read 72 million evicted pages |
| The 1 s pause between batches | 3.7 h of the 135.7 |
| Wikipedia | 120,900 of about 19 million entries after 120.8 h |

What the tool lacked, added with tests (`tests/test_seize_set.py`):

| Lacked | Now |
|---|---|
| An item could not hold a resource across components (a worker's slot through reading, embedding and a pause) | `Seize` and `Release` (CMP-13) |
| A job could not go round a counted number of times (a batch job that queues its own continuation) | `set` on Server and Delay (CMP-14), with a FanOut on rules |
| No amount that builds up, for a service time to depend on (the store slows as it grows) | `levels`, `add`, `levels.<name>` in expressions (CMP-15) |
| A component could not carry named figures of the modeller's own for its expressions | A level nothing adds to is such a figure: readable everywhere, listed by `parameters()`, overridable as `levels.<name>` |
| The diagram showed a Seize and a Release as two boxes on one resource, and nothing of `set`, `add` or the levels | Notes say from where to where a unit is held, what a component writes and adds; a line lists each level's start and, after a run, its end, mean and max (`test_vis1_the_diagram_says_what_is_held_written_and_built_up`) |

The model (`examples/nomad_embedding.yaml`) against the log, sections stored: +6.8% at 24 h,
+1.6% at 48 h, +3.8% at 72 h, +6.1% at 96 h, +4.2% at 120 h, +5.7% at the end. Fitted on the
first 1.4 million sections alone (three days), it predicts the last three days within 3%
(+2.9%, -1.5%, -1.5%). The two fits disagree on the growth (0.26 and 0.52 s per million), so
anything far past 2 million is a range, and a line carried 35 times past its data is not a
forecast: it says only which way things go.

What the model says (`examples/nomad_forecast.py`):

| Case | Everything but Wikipedia | Wikipedia |
|---|---|---|
| As it is | 16 to 23 days | not in 3 years (15 to 18 million of about 73 million sections after a year) |
| The store's slowdown gone (in memory, or on the SSD) | 7 days | 135 days |
| The same, without the 1 s pause | 7 days | 130 days |
| The same, sections stored twice as fast | 3 days | 72 days |

Not known, and said so: whether two jobs at once gain anything over one (both slots were always
busy, and the embedding server takes one request at a time); how much of the 0.15 s per section
is the embedding and how much the store; what sending 8 sections per call, which the code
allows and ZIMs do not use, would save. The last two need the real parts timed.

### Cold-drive round 14: a held resource, a job that goes round and a level (2026-12-26)

A fresh agent with the README and the command line only built a print shop: an operator kept
from prep to packing, posters printed one at a time, a printer that slows as its ink runs down.
Its model is now `examples/print_shop.yaml`. Its hand check held (3.5 posters of 90 s against an
arrival every 4 minutes is more than the printer can do, and the run said so).

| Friction | Fix (tests in `tests/test_seize_set.py`) |
|---|---|
| The report had no levels, though the README said they are reported | A Levels table: final, mean, max (`test_cmp15_the_report_has_the_levels`) |
| Time waiting for a unit at a Seize counted as time in it, so an item's `wait` left it out; those waiting showed as a time, and the queue as 0 | The wait is a wait in the item's stages; those waiting are the Seize's `queue_length` (`test_cmp13_waiting_at_a_seize_is_a_wait_and_a_queue`) |
| A missing attribute in an expression gave only the bare key | "the item has no attribute 'don'; did you mean 'done'? (it has: done, posters)" (`test_cmp14_a_missing_attribute_says_what_the_item_has`) |
| `validate` passed a Release with no Seize, an `add` to a misspelt level and `levels.<misspelt>` | All three are errors with the near name; a Seize nothing releases is a warning (`test_cmp13_cmp15_validate_finds_the_mistakes_a_run_would_stop_on`) |
| `operators.capacity` as an override said only "unknown component" | The message lists the components and gives `resources.<name>.capacity` and `levels.<name>` (`test_cmp13_an_override_of_a_resource_by_its_bare_name_says_the_path`) |
| No named constant for an expression; the level-as-dial way was not written down | README: a level nothing adds to is a figure of your own, swept as `levels.<name>` |
| No complete example of a loop; no word on whole-number attributes | README points to the example, the Merge the loop comes back through, and `choice` |

The four points first left open, then closed the same day:

| Friction | Fix |
|---|---|
| `optimize` and `advise` ranked settings of a saturated model without a word | Both say how many of the settings tried were not in a steady state, whether the best (or the model as it is) is among them, and why a time on finished items flatters them; `optimize` also says when the best beats the next by under 5% on fewer than 3 runs (`test_opt1_optimize_says_when_the_settings_it_ranks_were_saturated`, `test_cost_advise_says_...`) |
| Found on the way: a shared resource that is overrun (every unit held, the line for one growing) was not counted as unsteady, only components were | `stability` flags it as `resources.<name> saturated` (same test) |
| The diagram did not show a FanOut's rule and cut a long expression | Notes give the rules with where each goes, and any expression the box cuts, in full (`test_vis1_the_diagram_gives_a_fanouts_rule_and_a_long_expression_in_full`) |
| The sensitivity table's rank numbers skipped the knobs listed as having no effect | The rows shown are numbered 1, 2, 3 (`test_ana3_the_sensitivity_table_numbers_the_rows_it_shows`) |
| `advise` on a model with no costs said only that it had none | The message gives the `costs:` section to write, an `--override` that works on this model, and names `optimize` and `experiment` for a comparison without costs (`test_cost_advise_says_...`) |

NFR-4, found while running these: the fixed floor of 100,000 events a second failed with nothing
wrong in the engine, because the machine was busy with other work (load average 40; 47,000 to
77,000 events a second, the same with and without the change under test). The speed test now runs
a reference loop just before and after the engine and holds the engine to 0.05 events per
reference operation (0.064 to 0.072 measured at that load); the 100,000 floor is held too when
the machine is not busy. Still open under NFR-4: no comparison against the last run's figure.

### Budgets and allowances (2026-12-26)

Asked for by the user's direction ("set up costs and budgets"): a plan that includes an amount a
month and charges for the rest could be priced only outside the model, by a script that ran 40
separate months and counted those over 2,000 (`examples/home_projects_ci_minutes.py`).

| Added | What it is |
|---|---|
| `levels: {name: {start: 0, reset_every: 30 d}}` (CMP-16) | A level that goes back to its start each period; `levels.<name>` is then this period's amount, which a rule can act on (stop when the month's amount is used). |
| `costs.allowances.<level>: {included, over_per_unit}` (ANA-8) | Only the excess in each period is paid for; it is part of `cost.spend`. A part period has its share of the included amount. |
| `bill_to` on a Pipeline | Each job's billed units go to a level. |

Decisions: the reset is lazy (applied when the level is next read or added to), so no event is
scheduled and a finite model still runs to its end. An allowance prices what is *added*, not the
level's value, so a level that starts part full does not count its start as use. A part period is
pro rata, not full: otherwise a six-day run against a monthly allowance would never go over, and
`advise`, which scales a run's cost to a month, would be wrong by the whole allowance.

Checked on the home-projects CI (`examples/home_projects_ci_allowance.py`; the model file itself
is unchanged, the level, `bill_to` and allowance are added in memory). One run of 40 months:

| Option | Minutes a month | Months over 2,000 | Excess a year | At 0.008 USD a minute |
|---|---|---|---|---|
| Before 23 December: every tap runs invariants | 2,629 | 98% | 7,617 | 60.93 |
| Now: taps skip invariants | 1,835 | 28% | 739 | 5.91 |
| Now, and tests on the pull request only | 1,178 | 0% | 0 | 0.00 |
| Now, and invariants on pull requests and daily only | 1,396 | 2% | 4 | 0.04 |

The months script gave 2,593 (98%) and 1,795 (25%) for the first two, from 40 separate months;
the two agree within the spread between months. The price of a minute beyond the plan is an
assumption with a range (0.006 to 0.008), marked as such in the ledger; the minutes are what the
model is fitted to. What it shows: as things are now, going over costs about 6 USD a year, so no
further cut to the workflows pays for itself on money alone.

### The home server's nightly jobs since NOMAD's indexing began (2026-12-26)

Looked at while choosing the next system to model (read only: the journal's start and finish
lines for the timers, and the disk's kernel counters). Not modelled: six nights is too few to fit
anything, and it is written down so that nobody mistakes it for a model's result.

| Job | CPU time each night | Wall time before the disk was saturated | Wall time since |
|---|---|---|---|
| Minecraft backup, 03:00 (world saving is off while it runs) | about 2 s | 10 s (21 and 22 December) | 372 s, 15 s, 13 s, 197 s (23 to 26 December) |
| NOMAD backup, 03:30 | 1.2 to 2.6 s | 2.4 s, 4.8 s, 10.5 s (20 to 22 December) | 455 s, 1,067 s, 49 s, 371 s (23 to 26 December) |
| OneDrive mirror (one run, 24 December) | 105 s | - | 50 min 38 s |

The same two seconds of work take from 13 seconds to 18 minutes, night by night. A 30 s sample
of the data disk on the evening of 26 December: 60 reads and 52 writes a second, 29 ms a read,
busy 95% of the time, 3.4 requests in flight on average (2.0 on average since boot, busy 87%).
A disk shared fairly among three or four would slow a job three or four times, not 40 to 270
times, so sharing alone does not explain the worst nights; cold caches under the memory cap
(every read of the backup's own files going to the disk at 29 ms each) is the likely rest, and
that is not measured. What would settle it: the page-cache state and the store's activity at
03:00 on a slow night and on a fast one.

### Cold-drive round 15: a plan with an allowance (2026-12-26)

A fresh agent with the README and the command line only built a support desk that pays for an AI
drafting service by a weekly plan of credits, and answered four questions with it (what a week
costs, whether a third agent pays, a policy of skipping the draft when the week's credits are
used, which of two plans is cheaper). Its hand check agreed with the run: 500 tickets a week at 3
credits is the allowance exactly, a weekly spread of 74 gives 29.6 credits over a week, 385 a
quarter; the run gave 409 (330 to 489). Levels that reset, the allowance, a rule on a level and a
level as a dial all worked first time from the README.

| Friction | Fix (tests in `tests/test_allowances.py`) |
|---|---|
| A plan's flat fee could not be written; it was put on a Delay as a price by the hour | `per_period` on an allowance, paid whatever the use, a part period its share (`test_ana8_a_flat_fee_for_each_period_whatever_the_use`) |
| `reset_every: 7` was taken as seven seconds without a word | A period without a unit is refused, with `7 d` as the example (`test_ana8_mistakes_are_named`) |
| What each period had was in the JSON only; a level that ended on a reset showed `final 0` as if unused | The Levels table gives the period, how many, and the mean, least and most added; a line says what `final` is; `levels.<name>.period_mean`, `.period_max`, `.period_count` are metrics (`test_cmp16_the_report_and_the_metrics_give_what_each_period_had`) |
| `included` under `costs.components` said only "unknown amount"; a component or resource named as an allowance was not called one; a dangling "by the minute: )" | The message points to `costs.allowances.<level>`; "(it is a component)"; no empty list (`test_ana8_an_allowance_written_in_the_wrong_place_is_sent_to_the_right_one`) |
| `advise` led with the trade to judge and gave the priced answer, which disagreed with it, at the bottom | When the model prices the benefit, the best net is said first, with a pointer to the full section |

`experiment` rejected an unknown metric only after every run: it now finds it on one run of the
first scenario and one of the last, and says nothing else was run
(`test_exp1_a_misspelt_metric_is_refused_before_the_runs_not_after`).

Closed later the same day: `advise` writes a value one way (`1,000,000,000` both times;
`test_cost_advise_writes_a_value_one_way`), and `experiment --compact` gives one table, a row a
scenario and a column a metric (`test_exp1_an_experiment_in_one_table`).

Left open: `advise` bundles a dial's small change into a step with a large one; "periods over"
has no threshold (a week over by one credit counts).

### NOMAD: the real parts timed, and what that does to the forecast (2026-12-26)

The three things the log could not tell were timed by the NOMAD development session on a
development stack (a fast GPU, the store on an SSD with about 2,000 points, 1,364 short sections,
the machine under heavy load from other work, so ratios are firmer than absolute times). These
are that session's measurements, not checked here.

| Question | Measured on the development stack |
|---|---|
| How a section's time splits | One section per call: 32 ms, of which 21 ms embedding and 11 ms the store call (about 65/35). The store's share is a floor: a small collection on an SSD. |
| What batching saves | 8 sections per embedding call and one store call per batch: 15 ms a section; nearly all of the store's cost is per call (11 to 0.8 ms), embedding gains about 30%, nothing beyond 8. Through NOMAD itself with a throwaway patch: about 54 to 27 ms a section, the same points stored. About 12 ms a section is neither (extraction, the duplicate check, hand-off). |
| Two jobs or one | Per-section calls: 1.7 times with two. Batched: no gain from the second. (Its embedding server is not the home server's one-slot one, so this does not settle it there.) |

It also met what the code reading suggested: a worker killed in mid-batch left its job under the
30-minute lock, and later requests were queued but did not run until the job was removed by hand.

Run through the model (`examples/nomad_forecast.py batched`), with the batching taken as twice
as fast and the store's slowdown at both ends of what is not known:

| Case | Everything but Wikipedia | Wikipedia | Stored after a year |
|---|---|---|---|
| As it is | 16 to 23 days | not in 3 years | 15 to 18 million |
| Batched, the store's slowdown halved with it | 8 days | not in 3 years | 23 million |
| Batched, the store's slowdown as it is | 12 days | not in 3 years | 19 million |
| No slowdown (store in memory or on the SSD), unbatched | 7 days | 135 days | - |
| No slowdown, and twice as fast | 3 days | 72 days | - |

What it says: batching is worth having and about halves the wait for the smaller libraries, but
by itself it does not get Wikipedia done; the store's slowdown on the spinning disk is the
larger of the two. Both together bring Wikipedia to about ten weeks. Still not measured: the
store on a slow disk with a large collection, and the home server's own embedding path.

### Material that is used up: Take, and the cost of keeping a level (2026-12-26)

Levels could only build up and be read. Anything that is used up and must be waited for when it
runs out (stock, a rate limit's tokens, a quota) could not be modelled: a shared resource has a
fixed number of units and gives each back.

| Added | What it is |
|---|---|
| `Take` (CMP-17) | An item waits until a level holds its amount, and takes it. With `reset_every` on the level it is a quota that comes back. |
| `costs.levels.<name>.per_unit_hour` (ANA-9) | What it costs to keep an amount, by the unit-hour. |

Checked against a result from outside the tool, the economic order quantity. A stockroom sells
one an hour, an order costs 50, a unit on the shelf costs 1 an hour, a delivery takes 3.5 h
(`examples/stockroom.yaml`). The textbook's cheapest order is sqrt(2 x 1 x 50 / 1) = 10, at a
cost an hour of 50/q + q/2 + 1. Over 20,000 hours the model's cost an hour is within 0.2% of
that for q = 6, 8, 9, 10, 11, 12 and 14, and least at 10. With the delivery taking 6.5 h, the
buyers of two hours in each ten wait, an hour and a half and half an hour, as worked by hand.

Found on the way: an output named `no` is read by YAML as false; the message now says so.

A level may hold only so much (`max`): what is added when there is no room is lost and reported
as `lost` (`test_cmp17_a_level_holds_only_so_much_and_the_rest_is_lost`). Not modelled: an
addition that waits for room (a delivery that queues at a full tank), and stock that goes off
with age.

### Cold-drive round 16: a rate-limited client and a café's milk (2026-12-26)

A fresh agent built two systems from the README alone: a nightly job of 12,000 calls held to
5,000 an hour, and a café's milk with a fridge of 40 litres. The first matched every hand figure
(2.111 h, 2.028 h, 3.094 h, 3.023 h); the second chose a reorder point of 12 and an order of 36
at 5.96 an hour, where the hand figure, which leaves out waiting, overflow and nights, is 10% lower.

| Friction | Fix | Test (`tests/test_reorder.py`) |
|---|---|---|
| A `Take` whose amount can never be met ran in silence: 1,064 customers stuck, wait "0 s", waiting cost 0. | `validate` refuses an amount above what the level holds or goes back to; the run stops on one it meets; Stability names the item stuck at the head of the line and says it is in no latency or waiting cost. | `test_cmp17_an_item_that_can_never_have_its_amount_is_named` |
| `add: {on_order: levels.q}` validated, then died with a traceback. | `validate` says to write `{expr: ...}`, and the run says the same. `level.milk` for `levels.milk` is named too. | `test_cmp15_an_expression_written_as_bare_text_in_add_is_named_before_the_run` |
| Two `--sweep` flags gave one-at-a-time scenarios without saying so. | A note says so with both counts; `--grid` runs every combination. | `test_exp_two_sweeps_are_one_at_a_time_unless_a_grid_is_asked_for` |
| An override mistake in a late scenario was found after the earlier ones had run. | Every scenario's settings are checked before the first run; `optimize` checks every grid value. | same |
| `levels.quota.start=…` and `limit.amount.weights=…` were refused. | A level's figures and one key of a distribution are overridden by path. | `test_cmp18_a_reorder_rule_is_a_dial`, `test_exp_one_key_of_a_distribution_is_overridden` |
| `optimize --method grid` ignored `step` and `--trials` without a word; bayesian re-ran identical settings. | `step` is the distance between grid points; an unknown key in a space is refused; a note says a grid runs every combination; a setting come back to is not run again. | `test_opt_a_grid_takes_a_step_and_says_what_it_ran` |
| The report had no `short` or `taken` for a Take, and nothing on what a quota gave each period. | A Take table and a taken-by-period table under Levels. | `test_report_shows_what_a_take_did_and_what_a_quota_gave_each_period` |
| A reorder policy took a broadcast, a rule, a zero delay, two levels and three Sinks, and its copies counted as customers. | `reorder` on a level (CMP-18), priced by the order and the unit. The café with it costs 5.98 an hour at (12, 36) over 112 days, as the eight-part model did (`examples/cafe_milk.yaml`). | `test_cmp18_*`, `test_ana9_an_order_and_a_unit_ordered_are_priced` |
| What was lost for want of room could not be priced. | `costs.levels.<name>.per_unit_lost`. | `test_ana9_what_there_was_no_room_for_is_priced` |
| `experiment --replications 1` printed "p-value 0, significant yes". | One run against one run is "not tested", and the report says to ask for more. | `test_exp_one_replication_is_not_called_significant` |
| A Delay priced only by the item showed "server-hours provided 672". | No server-hours where nothing serves and nothing is priced by the hour. | `test_ana_a_part_priced_only_by_the_item_shows_no_server_hours` |

Not reproduced: "a 30-day run took 70 s where a day took 0.6 s". Here 1, 4, 8 and 30 days took
1.6, 3.3, 5.3 and 17 s (360,000 calls), in proportion; the machine's load average was 28 at the
time. Left open: stock that goes off with age (`shelf_life`, asked for by the agent); an addition
that waits for room; a `--sweep` value that is a mapping cannot hold a comma.

### Another real system: a chess net's generation loop (2026-12-26)

The engine in `~/src/lockdown` improves its evaluation net in generations: eight batches of
self-play, a merge into the corpus, a training run on all of it, then a match of the new net
against the old one that a sequential test (SPRT, 0 to 5 Elo) stops when decided, or at 6,000
games. Its pipeline logs time four generations (17 to 22 December). Only those times and the
matches' pair counts are in this repository (`examples/lockdown_generation.yaml`,
`examples/lockdown_sprt.py`, `tests/test_lockdown_example.py`).

| Stage | Measured | In the model |
|---|---|---|
| Self-play, a batch of 80,000 games | 1,920 to 2,330 s alone; 2,768 to 3,223 s in 5 of 32 batches, when the machine was shared | the 32 times as they were |
| Merge | 940 s at 389M positions, 1,264 s at 502M | 2.5 s a million |
| Train | 2,696 s at 389M, 3,046 s at 445M, 3,583 s at 502M; 4,588 and 4,711 s at 531M | 7 s a million |
| Match | 0.566, 0.566 and 0.564 s a game over 4,298, 2,558 and 6,000 games | 1.13 s a pair |

The match is modelled as the test itself: each game pair adds to a level what the test's formula
gives its score, and a rule stops the loop at a bound or at the cap. The formula gives the ratio
the match program printed for all six logged matches to within 0.01 (3.01, 2.98, 2.10, 1.52, 2.99,
1.62 against 3.00, 2.97, 2.10, 1.52, 2.98, 1.63). Generation 8 adds up to its log within 0.3%
before the match (19,235 s against 19,183 s).

What the model says (400 matches a row, `uv run python examples/lockdown_sprt.py`):

| True gain | Games at most | Shipped | Rejected | Undecided | Games played, mean | Minutes |
|---|---|---|---|---|---|---|
| 0 | 6,000 | 2% | 53% | 45% | 4,759 | 45 |
| 0 | 12,000 | 2% | 80% | 17% | 6,530 | 61 |
| 5 Elo | 6,000 | 50% | 2% | 48% | 4,863 | 46 |
| 5 Elo | 12,000 | 80% | 4% | 17% | 6,472 | 61 |
| 5 Elo | 24,000 | 93% | 6% | 1% | 7,028 | 66 |
| 7.5 Elo | 6,000 | 84% | 0% | 16% | 3,712 | 35 |
| 10 Elo | 6,000 | 98% | 0% | 2% | 2,687 | 25 |

- At the gains the last generations show (4 to 5 Elo), the 6,000-game limit ends about half the
  matches undecided, as three of the last four were. A limit of 12,000 costs 15 minutes more on
  average in a generation of about 7.5 hours, and leaves one in six undecided.
- Self-play is about two thirds of a generation (4.6 to 5.3 h of 6.7 to 8.1 h); training grows
  with the corpus, from 1.1 h at 588M positions to 1.7 h at 872M, generation 17.
- Not explained by the model: the two training runs at 531M took 8.6 and 8.9 s a million, where
  the three before took 6.8 to 7.1. Whether that is the corpus outgrowing memory (generation 9's
  first training run was killed) or the machine being shared, the logs do not say.
- An assumption: the spread of a pair's score is taken as fixed (the six matches pooled); the
  match program estimates it as it goes. The gain a generation brings is not modelled.

Friction found on the way, and fixed:

| Friction | Fix | Test |
|---|---|---|
| A model whose loops end by a rule was refused as never running out of work. | A loop through a FanOut with rules runs to its end unasked, with a limit of 50 million events against a rule that never lets go. | `test_a_loop_that_ends_by_rule_runs_to_its_end_unasked` |
| `play_pair.add.llr.weights` could not be overridden: only one key deep. | A key at any depth inside a mapping parameter. | `test_the_match_decides_as_the_test_is_built_to` |

### Another real system: a bike-share station and its truck (2026-12-26)

Public trip data of Capital Bikeshare (Washington DC), November 2026: 515,109 trips over 877
stations. One station of 40 docks loses bikes all day: 4,157 departures and 3,708 arrivals in the
four weeks from 2 November. The raw trips stay outside this repository; the counts by hour of the
week are in `examples/data/bike_station.json`, the model in `examples/bike_station.yaml` (the
rack is a level with `max` and a `reorder` rule; a rider who finds no bike goes away; a bike
brought to a full rack is `lost`), the study in `examples/bike_station.py`.

Worked from the trips alone, with hindsight: a truck must have brought at least 424 bikes in the
four weeks (106 a week) and need have taken none away.

The same rules were run two ways: on arrivals drawn from the counts by hour (8 weeks, 3 runs),
and on the station's own departures and arrivals second by second (4 weeks). A week:

| Truck called at | Fills to | Visits (drawn, trace) | Bikes brought | Riders with no bike | Bikes with no dock | Cost |
|---|---|---|---|---|---|---|
| 2 | 20 | 6.3, 6.0 | 114, 108 | 9.0, 6.5 | 14.6, 3.2 | 264, 209 |
| 2 | 26 | 5.2, 4.8 | 125, 114 | 8.2, 5.8 | 26.6, 6.5 | 284, 198 |
| 5 | 20 | 8.1, 7.2 | 121, 109 | 3.2, 4.0 | 16.8, 0.2 | 292, 216 |
| 8 | 26 | 7.5, 6.8 | 135, 122 | 1.2, 0.8 | 28.7, 9.0 | 322, 238 |
| 8 | 38 | 5.5, 4.8 | 166, 142 | 1.3, 1.2 | 60.9, 33.5 | 390, 290 |

- Visits, bikes brought and riders turned away agree between the two within about 10%. A rule
  that calls the truck at 2 and fills to 20 brings 108 bikes a week on the trace, against the
  hindsight least of 106.
- Bikes turned away at a full rack do not agree: the drawn arrivals give 10 to 30 a week more.
  Arrivals drawn hour by hour, each independent of the rack and of the departures, wander further
  than the real ones. The trace errs the other way: a bike that found the rack full that month is
  not in it. The truth lies between, and a rule should not be chosen on that column alone.
- The prices are assumptions (a visit 20, a rider or a bike turned away 3, a bike in the rack
  0.02 an hour). With them both ways choose a late call and a part fill (2 and 20 to 26); the
  cost is flat around there.
- Not modelled: where the turned-away go (another station), the truck's own round, and a truck
  that takes bikes away from a full rack (a level's rule only fills).

Found on the way, and fixed: the cost table showed the price paid for lost units in the column
for their number (`test_ana9_what_there_was_no_room_for_is_priced`).

### A level that is collected from (CMP-19), tried on two balanced stations (2026-12-27)

The bike-share study left one thing a level could not say: a truck that takes bikes away from a
full rack. `collect: {at, amount | down_to, lead}` is the mirror of `reorder`, priced by the
collection and the unit, with its figures as dials; a level may have both, and two rules that
would set each other off are refused. The diagram's legend now states a level's ceiling and
both rules.

Tried on the real second-by-second traces of two stations whose departures and arrivals balance
over the month (23 and 55 docks; with hindsight they needed 26 and 25 bikes brought and 6 and 31
taken away in four weeks). A week, with the same assumed prices as before and a collection priced
like a delivery:

| Station | Rule | Truck visits (bring, take) | Riders with no bike | Bikes with no dock | Cost |
|---|---|---|---|---|---|
| 23 docks | untended | 0, 0 | 6.5 | 1.5 | 61 |
| 23 docks | fill at 1 to 6 | 4.0, 0 | 1.8 | 15.5 | 176 |
| 23 docks | fill at 1 to 6, take at 22 down to 17 | 7.0, 6.2 | 12.8 | 10.5 | 372 |
| 55 docks | untended | 0, 0 | 6.2 | 7.8 | 125 |
| 55 docks | fill at 1 to 6 | 2.5, 0 | 0.5 | 13.5 | 184 |
| 55 docks | fill at 1 to 6, take at 54 down to 49 | 3.8, 4.0 | 3.2 | 3.2 | 259 |

At these prices a truck that reacts to the rack does not pay at a station that balances itself:
the bikes it brings in the morning are in the way in the evening, and the ones it takes are missed
the next morning. A rule that looked at the hour as well as the rack might do better; a level's
rule cannot say that yet. The prices are assumptions, so the finding is "tending by threshold costs
more than it saves here", not a figure.

### Hardware in the loop: a real disk as a part (SIL-8, 2026-12-27)

The user's direction: a real piece of hardware should snap in where a simulated part is. Until now
real calls were made one at a time, which is right for a function and wrong for a device, whose
behaviour under several requests at once is the thing to learn.

| Added | What it does | Test |
|---|---|---|
| `overlap: true` on a real part | Under wall-clock pacing each slot calls on its own thread (a `command` gets a process per slot) while the clock keeps going; the item leaves at the simulated moment the call came back. A reported `duration` is kept as the device's own time. | `tests/test_hardware.py` |
| `device:` | A serial port or character device: a line out, a line back, `send` as the line's text, `baud`, `timeout`. Tested against a pseudo-terminal; no physical serial device was to hand. | `test_sil8_a_device_on_a_serial_line_stands_in_for_a_component` |
| `examples/real_disk.py` | Each item is one direct read, or one write waited on until stored, on a test file in a directory that must be named. | `tests/test_disk_in_the_loop.py` |

The study (`examples/disk_in_the_loop.py`, figures in `examples/data/disk_in_the_loop.json`): a
file store reading 1 MiB objects from this machine's disk, up to 16 at once, arrivals at random.
Time in the disk, mean and 95th percentile in ms:

| Reads a second | First guess (16 slots, the time one read takes alone) | The real disk in the loop | Put right | In the real disk at once |
|---|---|---|---|---|
| 300 | 0.98, 1.37 | 1.58, 3.28 | 1.51, 2.17 | 0.5 |
| 600 (fitted) | 0.99, 1.39 | 1.57, 3.35 | 1.68, 2.57 | 0.9 |
| 1,200 | 0.99, 1.48 | 2.13, 4.72 | 2.17, 3.55 | 2.5 |
| 1,800 (fitted) | 0.99, 1.39 | 2.92, 5.66 | 2.96, 4.97 | 5.2 |

- The first guess is 38% to 66% too fast: a read is slower with others in the disk and slower
  when reads come spaced out than back to back, and the guess has neither.
- Put right is the same part with a read taking 1.1 + 0.30 for each read in the disk, times what
  it takes alone; the two numbers were fitted at 600 and 1,800 a second. At the two rates it never
  saw its mean is 4% under and 2% over the real disk. Its 95th percentile is still a quarter to a
  third under: the real disk has a longer tail than the one-at-a-time times give.
- The limit of the method, measured: the trip to the device and back (a thread, a process, a
  pipe, and the paced engine itself) adds about 2.3 ms a read up to 600 a second, 4 ms at 1,200
  and 20 ms at 1,800, where the engine is near what it can pace. An empty call through the same
  path costs 0.3 ms. So this suits devices that take milliseconds, to about a thousand requests a
  second; the times above are the device's own, taken inside the process that talks to it.
- A first version called the disk from threads of the engine's own process; the times it gave
  were inflated by the threads waiting on each other, and it showed the disk falling over at 800
  a second, which it does not. One process per slot fixed that. The disk also varies from run to
  run (0.9 to 1.6 ms for a read alone), being a virtual disk under another system.
- The home server's spinning disk would be a better subject. This session may only read there;
  running a test on it is the user's decision.

### Cold-drive round 17: four kinds of system (2026-12-27)

Four fresh agents each modelled a common kind of system from the README alone: an emergency
department, a call centre, a warehouse, a web service under retries. The machine was rebooted
part-way; the emergency department finished, the other three reported from what they had. Their
hand calculations agreed with the runs where they made them (Erlang-A abandonment 6.94% against
6.80%; warehouse pick hours 161.1 against 161.2; web-service mean latency 213 ms both ways). The
retry model showed what it was built to show: retries turned a ten-minute slowdown into a storm
that lasted to the end of the run; a retry budget or shedding at the gateway ended it.

| Found | Fixed | Test |
|---|---|---|
| An item served once and back in the same Server's queue was taken out by the first visit's patience clock (181 of 181 leavers in the agent's probe). | Each wait has its own clock. | `test_cmp12_a_second_visit_has_its_own_patience` |
| Seize had no patience: patients waited 14.7 days for a bed. | `patience` and a `left` port on Seize. | `test_cmp13_an_item_waits_for_a_unit_only_as_long_as_its_patience` |
| 28,605 waiting at a Seize: 4.4M events took 366 s. SimPy's line sorts itself for every request that joins. | The line puts a newcomer in its place: 30,000 waiting took 37 s, now 1.5 s. | `test_nfr_a_long_line_for_a_resource_keeps_its_order_without_being_sorted_again` |
| `optimize --method bayesian` and `advise` ran one setting at a time (4 to 12 minutes; `experiment` did as many runs in half a minute). | Settings go to the worker pool in batches, and seeds are checked for sameness once, not for every batch. A 32-trial search on the bike station: about 270 s before, 32 s now. | `tests/test_optimize.py`, `tests/test_advise.py` |
| `sensitivity` tried only `capacity` on a part staffed by shifts and reported "no measurable effect". | Each window's number on duty is a knob (raising the part's capacity with it where needed). | `test_ana_sensitivity_tries_each_shift_windows_number_on_duty` |
| `experiment`, `sensitivity` and `optimize` had no `--override`. | They have. | same test |
| A priority written from the item's attributes passed `validate` and stopped the run with `'NoneType' object has no attribute 'attrs'`; a class could not be drawn at the Source. | The item is made before its priority, work and size are read; `kinds: {urgent: 0.1, ...}` draws a mix. | `test_cmp_priority_may_be_written_from_the_items_own_kind`, `test_cmp_a_source_makes_a_mix_of_kinds` |
| No timeout while in service: the caller could only learn of it when the callee finished. | `timeout` on a Server and a `timed_out` port: the request goes on at that moment, the Server still does the work, reported as wasted. | `test_cmp_the_sender_stops_waiting_while_the_server_still_does_the_work` |
| A failed request reaching a Sink counted as completed and earned its value. | `counts_as: lost` on a Sink. | `test_ana_what_reaches_a_sink_for_the_lost_is_not_completed_and_earns_nothing` |
| A one-week run said "done in time 100%" while 15% of the orders had not finished. | The cost table has a column for those not finished at the end, and a sentence when they are more than a twentieth of the completed. | `test_ana_items_not_finished_at_the_end_are_said` |
| The lines of all orders on a cart could not be added up (`disallowed construct GeneratorExp`); `item.count` did not exist and the message listed nothing. | `total(item, 'lines')`, `item.count`, and messages that say so. | `test_expr_an_attribute_is_added_up_over_a_batchs_members` |
| A saved model turned `5 min` into 300.0 and a capacity of 3 into 3.0. | Values are written as they were given. | `test_mod_a_saved_model_keeps_the_values_as_they_were_written` |
| `--charts` wrote nothing and said nothing without matplotlib; the optuna message gave a pip command in a uv project. | Both say which extra, and how under uv. | by hand |

Left open from round 17: a price for waiting at some queues only (boarding a ward bed is priced
like waiting to be seen); a Take that serves by priority or lets a later item past one that cannot
be met; a Server that is both on shifts and a shared resource (wrap-up time, a doctor seen twice);
`schedule` on some days of the week only; a Poller that only flushes; a metric expression in
`experiment --metric`; paired differences in the compact experiment table; a breakdown by hour of
the week; a time series in the report; a retry as one part; a breaker with a half-open state;
`advise` saying "nothing does better" above a table row that reads as if one did (not reproduced:
the agent's model went with the reboot); progress lines without a total. The four agents ran at
once, each with runs on all 24 cores; the machine had to be rebooted while they ran, cause not
established. Agents are run one at a time from here on.

### A retry storm, with the timeout that round 17 added (2026-12-27)

The agent's web-service model went with the reboot, so the heart of it was rebuilt as an example
(`examples/retry_storm.yaml`, `examples/retry_storm.py`): 20 requests a second to a payment
service of 8 workers (0.3 s each), callers that wait 2 s and ask again with backoff and jitter, and
the service five times slower from minute 10 to minute 20 of an hour. One hour, one seed:

| Retries | Queue in front of the service | Answered in time | Refused at the door | Gave up after waiting | Worker-hours on requests nobody waited for | Answered in the last 20 minutes |
|---|---|---|---|---|---|---|
| 3 | no limit | 12,207 | 0 | 59,627 | 6.7 | 0% |
| 0 | no limit | 34,098 | 0 | 37,887 | 4.2 | 91% |
| 3 | 16 | 59,969 | 11,982 | 32 | 1.3 | 100% |
| 0 | 16 | 59,964 | 8,831 | 3,189 | 1.3 | 100% |

With retries and no limit the service never comes back: forty minutes after the slow spell it is
still working through requests whose callers left long ago, and every new one times out behind
them. Without retries it comes back, slowly. A queue of 16 in front, refusing what does not fit,
ends it either way, and with it retries help (32 give up, against 3,189). The figures are the
model's own (all numbers chosen, none measured); the test is
`test_ex_retries_turn_a_slow_spell_into_a_storm_and_a_short_queue_ends_it`.

### A real disk on another machine, busy with someone else's work (SIL-8, 2026-12-27)

The home server's 4 TB spinning data disk in the loop, asked for by the user. The model ran on the
development machine; each of 8 slots was one ssh session running `examples/real_disk.py` there, timed
there. No directory on that disk can be written without privileges, so the part gained
`PROXIM_DISK_FILE`: it reads a file that is already there (4 KiB direct reads at random places) and
makes and writes nothing. Nothing was written on the server and nothing left running.

The disk was not idle: another workload kept it about 93% busy the whole time, some 300 reads a
second at 26 ms each. What a second user of that disk got, 40 s at each rate, in the order run
(`examples/data/remote_disk_in_the_loop.json`):

| reads a second asked for | mean (ms) | median | 95th percentile | the other workload's reads meanwhile (ms each) |
|---|---|---|---|---|
| 20 | 325 | 34 | 1,439 | 49 |
| 2 | 741 | 691 | 1,506 | 33 |
| 20 | 331 | 35 | 1,459 | 51 |
| 2 | 652 | 654 | 1,511 | 30 |
| 10 | 571 | 439 | 1,489 | 45 |
| 5 | 687 | 597 | 1,505 | 38 |
| 20 | 338 | 34 | 1,462 | 49 |
| 40 | 197 | 26 | 1,397 | 53 |

- A read waits up to a second and a half whatever the rate, and never much longer: the longest of
  2,900 reads was 1.6 s. At 2 a second the wait is spread evenly up to that limit.
- The more reads asked for, the sooner each is served: half of them in about 34 ms at 20 a second.
  The three spells at 20 agree within 4% and the order was mixed, so it is the rate and not the hour.
- The other workload pays for it: its reads went from 30 ms to 50 ms.
- A reading of this, not shown by the figures alone: the disk stays with the work near where its
  head is, a read elsewhere waits until it has aged a second and a half, and once the head has moved
  it stays while there is more to do there.

What it says about the method: the first guess and its correction (`load_factor` rising with the
reads in the disk) cannot be fitted here, because a read gets faster with load, not slower. The fit
came out as a constant. The real part showed that the model was missing a part, not a number: a
server shared between two places that stays with one until it is empty or the other has waited too
long. Left open: that part (serving in turns with a waiting limit), then the same check as for the
development machine's disk. At 40 a second the 8 slots were full (990 ms from arrival to answer), so
8 ssh sessions bound the method to about 40 requests a second on a disk this slow.

### A server that works in turns (CMP-20), checked against the busy disk (2026-12-27)

The part the real disk showed was missing. `TurnServer` holds a line for each group of items (`by`,
the kind unless given), serves the group whose turn it is with `capacity` servers, and chooses again
at each arrival and each end of service: the group in turn while it has work, unless another group's
oldest item has waited `max_wait`, the turn has lasted `max_stay`, or `max_served` items have been
served in it; then the group whose oldest item has waited longest. Items in service are finished
before the turn passes, and `switch_time` is lost at each change. With nothing waiting it stays
where it is. Hand checks in `tests/test_turns.py`: with no time lost the mean wait is that of one
queue (33.3 ms for 4 a second at 0.1 s each); orders and times of small cases worked by hand.

The busy disk (`examples/disk_in_turns.py`): the other workload is 8 readers that ask again as soon
as they are answered, 1/300 s a read; ours arrive at a rate through 8 slots. Fitted at 5 and 20 reads
a second on mean, median and 95th percentile; 2, 10 and 40 are the check
(`examples/data/disk_in_turns.json`). The fit chose a limit on the turn's length (1.4 s) over a
limit on the wait (miss 0.38 against 0.61), 4 ms for one of our reads and 20 ms to move over.

| our reads a second | real disk: mean, median, p95 (ms) | TurnServer: mean, median, p95 |
|---|---|---|
| 2 | 696, 672, 1,508 | 698, 698, 1,369 |
| 5 (fitted) | 687, 597, 1,505 | 697, 716, 1,374 |
| 10 | 571, 439, 1,489 | 552, 481, 1,372 |
| 20 (fitted) | 331, 34, 1,453 | 337, 32, 1,375 |
| 40 | 197, 26, 1,397 | 184, 32, 1,375 |

- Means at the three rates not fitted: 0%, -3%, -7%. The 95th percentile is 7 to 9% low throughout.
- That the turn's length fits better than the wait says the disk leaves the busy place about every
  second and a half whether or not anyone has waited that long: at 2 a second the real waits are
  spread evenly from nothing to the limit, which a limit on the wait does not give.
- Not matched: what our reads cost the other workload. Its reads went from 32 to 53 ms on the real
  disk, 28 to 33 in the model. And at 40 a second the real arrival-to-answer time (990 ms) has the
  full ssh slots in it, which the model's slots do not (727 ms).
- The three points first left open, closed the same day: `holds` (a group's line holds only so many;
  the rest leave by `left`), `order: round` with `groups` (a fixed round; an overdue group still
  jumps it), and `when_idle: move_on` (the server keeps going round, one group at a time, losing
  `switch_time` at each). The last is the textbook's polling system, and agrees with it: two queues
  of 2 a second, 0.1 s each, 0.3 s between them, mean wait 0.4333 s by the formula for exhaustive
  service, within 3% in the run (`test_cmp20_a_server_that_keeps_going_round_waits_as_the_textbook_says`).
- Still open: the server's data disk with and without the vector store on it. What two ten-minute
  readings and the log show (2026-12-27 and 28, read only) is that the store's load on the disk is
  not in step with the indexing:

  | When (UTC) | The store's reads a second | Its writes a second | Sections indexed a second | A batch's extraction (median) |
  |---|---|---|---|---|
  | 27th, 20:40 to 21:55, the disk test | about 300 | under 1 | 0.26 (0.66 in the test's half hour) | 466 s |
  | The day before that | not sampled | not sampled | 2.28 | 0.9 s |
  | 27th, 23:25, a large delete under way, indexing paused | 910 | 2 | 0 | - |
  | 28th, 00:38, indexing resumed | 46 to 136 | 46 to 83 | 5.7 | 0.6 s |

  Hour by hour the indexing went between 0.4 and 5.1 sections a second on the same files. So reads
  for each section stored (14 in the last row, over a thousand in the first) is not a figure of the
  system: the store has spells of heavy reading of its own, and the indexing nearly stops in them.
  The model needs those spells as a part (how often, how long), which needs a series and not a
  reading. One reading a minute is being kept for a day from 2026-12-28 00:50 UTC
  (outside this repository); the model follows from it.

### From the left-open list: a price for one queue, the run over time, and three smaller ones (2026-12-28)

| Left open by | Now | Test |
|---|---|---|
| Rounds 15 and 17: waiting could be priced only by the kind of item, everywhere at once | `per_waiting_hour` (or `per_waiting_minute`) on a component or a resource: each item-hour waited there, and nowhere else. It counts the line a TurnServer or a Seize keeps as well. A column "for waiting there" in the report. | `tests/test_costing.py::test_ana7_waiting_has_a_price_at_one_place_only`, `test_ana7_waiting_for_a_shared_resource_or_at_a_turn_server_has_a_price` |
| Round 17 (emergency room, call centre): the report had only whole-run figures | An "Over time" table and `timeline` in the results: up to 24 equal spans on round clock times; completed, mean and 95th percentile of the time taken, mean in the system. Exact, from each completion's time and the full curve of items in the system. A completion on the hour counts in the hour before. | `tests/test_timeline.py` (four, worked by hand) |
| Round 17: a `schedule` held every day | An entry may name its days: `mon-fri 07:00`, `sat,sun 09:00`. | `test_cmp_a_schedule_holds_on_some_days_only` |
| Round 17: `experiment --metric` took only a path | `--metric 'name=m["a"] / m["b"]'`: worked out for each run, with intervals and comparisons like any other; a wrong path in it is found on the first run. | `test_exp_a_metric_of_ones_own_is_worked_out_from_the_others` |
| `swap-compare --override` was accepted and not applied | Both sides run with the overrides. | `test_sil_swap_compare_runs_both_sides_with_the_overrides` |

Still open from the same list: Take by priority; a Server both on shifts and holding a shared
resource (wrap-up time); a Poller that only flushes; paired differences in the compact table; the
timeline by kind and by hour of the week; retry as one part; a half-open breaker; progress
totals; the optimizer's refine step one at a time; the default worker count not capped by memory.

### The server's data disk from a day of readings (2026-12-28)

The data-disk model that waited for a day's series (see "Still open" under CMP-20). One read-only reading a
minute for 24 hours (1,440 readings from 00:49 UTC on 28 December) of the disk's counters and the store's
and the indexer's own I/O counters, set beside the sections embedded in the indexer's log. Only rates are
kept: `examples/data/nomad_data_disk.json`. Nothing was run on the disk and nothing changed on the server.

What the day shows:

- The disk was 93 to 96% busy in every hour, whatever was going on.
- It has two states. Light: the store reads about 50 times a second and writes 60 to 70, and indexing runs
  at about 6 sections a second. Heavy: the store reads about 250 times a second, writes about 10, and
  indexing drops to about 1. Reads and writes a minute move against each other (correlation -0.89), and the
  busy time splits as about 3.1 to 3.5 ms a read and 11 to 12 ms a write.
- Heavy spells took 62% of the day, in runs from 11 minutes to 7.5 hours. Nothing in the indexer's log
  starts them. The rise in seconds a section with the size of the store that the earlier forecast fitted
  as a slope (`nomad_fit.py`) is at least in part the growing share of these spells.
- The whole day indexed 3.12 sections a second.

The model (`examples/nomad_data_disk.py`): two indexing jobs go round `embed` and `disk`; the disk is a
ProcessorSharingServer that in a spell also serves a fixed number of the store's readers. Disk time a
section (140 ms) comes from the light minutes' counters; embedding time (50 ms) and readers (9) are fitted
to the first half-day.

| half-day | state | real sections a second | model | off by |
|---|---|---|---|---|
| first (fitted) | light | 6.15 | 6.07 | -1% |
| first (fitted) | heavy | 1.31 | 1.26 | -4% |
| second (held out) | light | 5.81 | 6.07 | +5% |
| second (held out) | heavy | 0.69 | 1.26 | +84% |
| second (held out) | both | 2.56 | 3.02 | +18% |

- The answer it gives: with the store's reading off this disk there are no spells, and indexing runs at the
  light rate all day, about 6 sections a second, 1.9 times the day's rate.
- What it does not give: the gain from a quicker disk for indexing's own writes. The light rate is fitted
  as well by a slow embedder whose writes do not wait, and the log's rate when the store was small was 6.7
  a second, so the gain beyond 1.9 times may be small. Telling the two apart needs the embedder timed alone.
- The miss on record: heavy spells are not all alike. In the second half-day the store read as much but
  indexing got half as much. What is left for indexing in a spell is a small remainder of the disk, so a
  small change in the store's share doubles or halves it. A fixed number of readers does not carry that.
- Still open: what starts a spell (a question for the NOMAD session; the guess is the store's own optimizer),
  and a spell as a part that switches on and off within one run rather than two runs weighted by minutes.

### A shared server whose capacity changes over time (2026-12-29)

From the data-disk model's still-open list: a spell inside one run. `ProcessorSharingServer` takes
`rates: [{for: 2h, rate: 1}, {for: 30m, rate: 0.2}]`, gone through in order and then again from the start;
work in hand goes on at the new rate, and rate 0 stops it. `rate` and `rates` together are refused.
Tests in `tests/test_resources.py` check completion times worked by hand (two rounds, two items sharing,
a stop at rate 0) and the error messages.

Used on the data disk: the 15 recorded spells of 2026-12-28 (`spells` in `examples/data/nomad_data_disk.json`)
as one day's run, the disk's capacity for indexing dropping in each spell. Fitted to the first half-day the
drop is to 36%; the first half is then 3.60 sections a second against 3.59 real, and the held-out second
half 3.51 against 2.65 (+32%). The same miss as with two weighted runs, now from one run: spells are not
all alike, and one depth for all of them does not carry the second half-day.

What the NOMAD session found from logs and settings (2026-12-29, nothing run):

- The store's logs do not record optimizer runs at the default level, so the cause of the spells is not
  confirmed. The reading pattern fits index builds or segment merges over vectors that are not in memory.
- The collection runs on the store's defaults. The group it runs in was at its memory limit (6.34 GB of
  6.44 GB), and the raw vectors alone are about 7.1 GB.
- In one hour, embedding took about 18% of the time and writes to the store about 24%; 58% was neither.
  So removing the write cost alone gains at most about 1.3 times; the 1.9 times above needs extraction and
  embedding to speed up too once the disk is not saturated. The model lumps that 58% into disk time.
- The memory limit was raised at 17:55 UTC on 2026-12-29 (the user's decision, made through the NOMAD
  session). A second day of once-a-minute readings began at 20:36 UTC to see whether the spells shrink.

### Take in an order of its own (2026-12-29)

From the left-open list of round 17. `Take` gains `order`: `arrival` (the default, unchanged), `priority`
(the waiting item with the lowest `item.priority` is served next, even one that came after the one at the
head) and `fits` (the first in line whose amount is there goes past one that cannot be met). With either,
all who wait are in one line at the Take and the choice is made again whenever an item comes or the level
changes. `tests/test_take.py` checks both against cases worked by hand, beside the first-come result on the
same arrivals.

### What would make it faster on the hard disk: the options ranked (2026-12-29)

The user's decision, relayed by the orchestrator session: nothing of NOMAD moves to the SSD; the question is
what makes indexing and search work better with everything on the hard disk. Ranked from the day of
readings, the model above and the NOMAD session's hour of request logs. The yardstick: the model was 18 to
32% high on the half-day it was not fitted to, so a gain smaller than about a third is not recommended on
this evidence.

| Option | Expected gain in indexing | How sure | Cost | Verdict |
|---|---|---|---|---|
| More memory for the store's group (done 17:55 UTC 2026-12-29) | Up to 1.9 times if the spells go (3.12 to about 6 sections a second); with the model's miss, 1.4 to 1.9. Less if the vectors (about 7.1 GB) still do not fit beside the rest of the group. Shrinks again as the store grows | Medium; being measured for 24 hours | None beyond memory other services lose | First; wait for the readings |
| Quantized vectors held in memory | The same ceiling, and it holds as the store grows (about 1.8 GB at 2.3 million points against 7.1 GB) | Medium: rests on the spells being index builds reading vectors at random, which fits but is not confirmed | One rewrite of every segment, a long spell by itself; a small loss of search accuracy | Second: if memory alone is partial, or before the store outgrows it |
| No index builds while ingesting, one at the end | The same ceiling if the spells are index builds | Lower: the same unconfirmed cause, and the build at the end is one long spell | Search is slow until the build | Third: only when search is not needed during an ingest |
| Bigger write batches | At most 1.3 times: writes to the store were 24% of the hour measured | The bound is firm, the gain inside it is not | A change to NOMAD | Not on this evidence: under the yardstick |
| Fewer files at once | The model: one job 5.3 a second against 6.1 with two (-13%), three 6.4 (+5%) | Inside the model's error | None | No |
| Indexing only between spells | About none: in a spell indexing gets about 1 a second anyway (a fifth of the day's total), and the store's work in a spell is fixed, so it ends about a fifth sooner | Low | Scheduling in NOMAD | No |
| One optimizer thread | Sign unknown | None | None | No, unless tested |

- Search is not in any of these readings. Memory and quantization are the two that also cut the random
  reads a search makes; the others do nothing for it or slow it.
- What would firm the ranking up: the store's optimizer state beside the disk readings (its status call
  timed out), and the 58% of indexing time that is neither embedding nor writing split by where it waits.
- First readings after the memory increase (7 minutes at 20:36 UTC): the store holds 6.1 GB against 3.6
  to 5.1 on the 28th, so the memory is being used. Too little to say more.

### Worker processes within the free memory, and a refine step that uses them (2026-12-29)

Two from the left-open list, both about running beside other work on a full machine.

- The default number of worker processes was one a processor (24 here) whatever memory was free. It is now
  also no more than one for each half gigabyte available (`experiments.default_workers`, read from
  `/proc/meminfo`), and `PROXIM_WORKERS` sets it outright. `--workers` still wins.
- The optimizer's refine step ran one setting at a time. It now sends every neighbour of the best setting
  (one step up and one down in each numeric parameter) to the workers together and moves to the best of
  them; the step halves when none is better. The budget (`refine`) counts settings as before.

Tests in `tests/test_experiments.py`: the cap by hand at 64, 3.2 and 0.1 GB and with the variable set, and
the four neighbours of two parameters arriving as one batch.

### A Poller that only flushes, and the paired change in the compact table (2026-12-29)

Two more from the left-open list.

- `Poller.period` is no longer required. Without it there are no ticks: `flush` must be connected (a clear
  error when it is not), and what waits leaves only with an item arriving there. Hand case in
  `tests/test_agent_round13.py`: events at 5, 95 and 250 s leave at flushes at 105 and 300 s, with 0 ticks.
- `experiment --compact` showed means only. Each cell of a scenario other than the base now carries, in
  brackets, its change against the base paired run for run on the same seeds, with `?` when that change is
  not significant at 5% (and for every cell when there is one run each). `tests/test_experiments.py`.

### The timeline by kind and by hour of the week (2026-12-29)

From the left-open list. Each span of `timeline` carries `by_kind` (how many of each kind completed) when
more than one kind completed in the run, and the report's Over time table gains a column a kind (two to six
kinds). A run of two weeks or more adds `timeline.hour_of_week`: for each of the 168 hours from Monday
00:00, the items completed in it over all the weeks and their mean time in the system; the report names
the hour with most completed and the slowest. A completion exactly on the hour counts in the hour before,
as in the spans. Hand cases in `tests/test_timeline.py`.

### Retry as one part, and a breaker with a half-open state (2026-12-29)

From the left-open list of round 17, where a retry was a FanOut and a Delay with the count kept by hand
and a breaker could not be built at all (`proxim/components/retries.py`).

- `Retry`: a failed attempt in, `again` or `gave_up` out. `attempts` (default 3), `backoff`, `factor`
  (default 2), `max_backoff`, `jitter` (`full` or `none`). The tries are counted on the item
  (`attrs.tries`), so a rule elsewhere can read them.
- `Breaker`: closed, open, half open. It learns the outcome of a call by the call passing through its
  `failed` or `passed` input on the way to wherever it was going. `trip_after` failures in a row open it;
  after `open_for` it lets `trials` calls through and refuses the rest; only those trial calls decide
  whether it closes or opens again. A pass while closed starts the count of failures again.

`tests/test_retries.py` checks both against timelines worked by hand: waits of 2, 4 and 5 (capped) seconds;
a call answered on its third try at 12 s; the breaker open at 5 s, half open at 15 s, closed at 17 s; a
failed trial opening it again; two trials that must both pass. `examples/retry_storm.yaml` is left as it
was (its figures are on record); the two parts replace four of its parts in a new model.

### A shared resource that keeps shifts, and the whole of a search in the progress note (2026-12-29)

The last two of the left-open list.

- A Server could be on shifts or use a shared resource, not both, so a doctor on shifts who is needed at
  two places (to see a patient, and again to wrap up) could not be written. The hours now belong to the
  resource: `resources: {doctors: {capacity: 2, shifts: [...]}}`, written like a Server's shifts, with
  `capacity` a window for fewer on duty. A unit going off duty finishes what it holds and is then kept
  from everyone until it is back. The resource reports `on_duty`, and its `utilization` is of the units on
  duty. A Server's own `shifts` beside `resource` are still refused, with the same message.
  Hand cases in `tests/test_resources.py`: a patient seen past the end of the shift whose wrap-up waits a
  week less 4 h 20 min; two doctors, then one.
- The "still running" note counted the runs of one batch. A search (`optimize`, and what uses it) now says
  how many of at most how many runs in all are done and about how long they all need
  (`experiments.expected_runs`). `tests/test_cli.py`.

With these the left-open list of round 17 and of 2026-12-28 is closed. Older leftovers that remain, none
asked for since: a shelf life for stock, an addition that waits for room, `--sweep` values with commas, a
level rule that looks at the hour, NFR-4, MCP-2 schemas, GitLab child pipelines.

The memory increase on the server, first reading (the NOMAD session's figures, 2026-12-29): indexing went
from about 0.7 sections a second in the six hours before to 1.71 in the three hours after (2.03 in the
first two, 1.16 in the third), with the store reading 187 times a second and its cache still filling. Not
a steady state; the day of once-a-minute readings that began at 20:36 UTC is what it will be judged on.

Quantized vectors, the open point (the NOMAD session, from the store's source at the server's version,
2026-12-29, not measured): with scalar quantization on, an index build scores against the quantized
vectors and not the originals. The originals are still read in an optimization, but in file order (the
copy into the new segment, the encoding, a warm-up before the build). So the premise of the second option
in the ranking is supported by the code: its random reads would go. Still unmeasured: fault counts, and
that the quantized copy stays in memory at this version. The warm-up also bears on today's spells: each
optimization first reads the whole new segment's vectors, and under a tight memory limit those pages can
be gone again before the build uses them.

The memory increase judged on a day of readings (2026-12-30; 1,439 minutes from 20:36 UTC on the 29th,
beside the 1,439 of the 28th, a minute counted heavy when the store reads 100 times a second or more):

| | 28th (before) | 29th-30th (after) |
|---|---|---|
| sections indexed a second, whole day | 3.12 | 2.39 |
| share of minutes heavy | 70% | 79% |
| sections a second in heavy / light minutes | 1.92 / 5.87 | 1.45 / 5.84 |
| store reads a second in heavy / light minutes | 214 / 50 | 215 / 52 |
| major page faults a second, whole group | 203 | 218 |
| store's memory, mean | 4.1 GiB | 6.7 GiB |
| disk busy | 95% | 95% |

So the increase did not make indexing faster: the store holds 2.6 GiB more and faults as often. The first
option of the ranking ("up to 1.9 times") is not borne out. That figure was what the model gives with no
heavy spells at all, and the spells did not go; the last one of the day had run 969 minutes without a
break when the readings ended (the longest on the 28th was 454). The group stood at 9.2 GB of its 9.7 GB
limit at the end, 7.5 GB of it file cache, against raw vectors of 7.1 GB at the last count and more since,
with the payload and index files sharing that cache: by these figures the vectors still do not all stay in. What the model had right is the two states: the light
rate is unchanged (5.84 against 5.87), and its fitted state rates (6.07 and 1.26) at a 79% share give 2.27
a second against the 2.39 measured (-5%, arithmetic, not a run). What it cannot say is how long a spell
lasts, which is the store's own work and grows with the store. One day each side, and the store grew
between them, so the drop from 3.12 to 2.39 is not shown to be the memory's doing; that nothing improved is.

For the second option the NOMAD session measured on its development copy at the server's version (one run
of each configuration, nothing run on the server): with `always_ram` the quantized copy is held in heap,
86 MB for 100,000 vectors against 77 MB expected, so about 1.8 GB at 2.32 million points and 0.77 GB for
each further million. It cannot be evicted as file cache can and counts against the group's limit. After
this day it is the option that is left with a reason behind it: a copy of 1.8 GB fits where 7.1 GB did not.
