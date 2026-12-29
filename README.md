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
and each is traced to a test (`uv run pytest`, 758 tests).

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

A run that is still going after 10 s says on stderr how much simulated time is done and how
long is left at that rate, and says so again each time it has taken twice as long. `--max-wall
TIME` (for `run` and `diagram`, e.g. `--max-wall "5 min"`) gives up then and reports what ran.
The commands that make many runs (`experiment`, `sensitivity`, `optimize`, `calibrate`) say
how many of their runs are done in the same way.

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
uv run proxim import github_actions jobs.json --out run.json     # or gitlab_ci, fio, blktrace, iperf3, ping, csv
uv run proxim propose run.json --prefix myrepo --save
uv run proxim specs list --prefix myrepo/
```

The full loop as a script: [examples/closed_loop.py](examples/closed_loop.py).

A latency-bound distributed system rather than a throughput-bound one, parameterized
from a real system's logs: [examples/home_projects.yaml](examples/home_projects.yaml)
(phone, cloud droplet, polling PC and the timers between them). Its report ends with a
**latency breakdown** that attributes end-to-end latency to each stage, which is what
finds the bottleneck when every component is nearly idle. A report starts with warnings when a
Source emitted nothing in the measured window, a kind never completed, or a kind completed fewer
than 30 items; when one kind ends in several sinks the Items table adds a `kind @ sink` row per
sink (push-to-deployed next to push-to-green) with the metric path to use. Every Sink accumulates it as
items complete, so it needs no `keep_items`:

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

A batch of work on a pool of workers: [examples/test_suite.yaml](examples/test_suite.yaml) is
this project's own pytest suite, 29 test files as the steps of one `Pipeline` job on a
`Server` of workers, from three timed serial runs. One worker reproduces the measured 84 s.
With the startup time calibrated on a real two-worker run it predicted three, four and eight
workers within 10%, 7% and 2% of real `pytest -n` runs, and shows why more than four buys
nothing: one file, `test_live`, is 19 s of the 25. Splitting work by test instead of by file
it predicted 18.7 s at eight workers; the real run took 18.8 s.
The project took its own answer: the suite now runs on eight workers by default (pytest-xdist,
`addopts = "-n 8"`), 18.5 to 19.2 s where one process takes 95 s; `uv run pytest -n 0` runs
in one process.

That second model is [examples/test_suite_by_test.yaml](examples/test_suite_by_test.yaml)
(and [examples/test_suite_by_test.py](examples/test_suite_by_test.py) in Python): 351
unlike tests are a list, not a distribution, so the `Source` replays them. `replay: [{work:
'10 s', name: test_a}, {at: '1 min', work: '2 s'}]` hands out exactly those items, each with
its own work (and size, priority, kind, attributes), at its own time when it gives one; a
`Server` with no `service_time` takes each item's work. `proxim measurements RUN.json
--replay` prints a measurement run as such a list (one item per record, or `--replay
component` for one per component at its mean), and `replay_items` does the same in Python.
A whole batch model, with rush jobs first:

```yaml
name: print-shop
components:
  - name: jobs
    type: Source
    params:
      replay:
        - {work: 45 min, kind: normal, priority: 1}
        - {work: 5 min, kind: rush, priority: 0}
        - {at: 30 min, work: 8 min, kind: rush, priority: 0}
  - {name: printers, type: Server, params: {capacity: 2}}
  - {name: out, type: Sink}
connections:
  - {from: jobs, to: printers, queue: {discipline: priority}}
  - {from: printers, to: out}
```

`proxim run shop.yaml` gives the finishing time and, per kind, how long its items waited
(`items.rush.wait.mean`); `proxim experiment shop.yaml --sweep
printers.capacity=1,2,3 --metric last_completion` compares pools (`--compact` gives one table, a
row a scenario and a column a metric). A queue that chooses
(priority, lifo, random) chooses among everything that arrived at the same instant. A CSV
column of the jobs' own classes (`kind`: rush, normal) becomes the items' kinds, and CSV times
may carry units (`45 min`).

`replay_blocks: 1 d` cuts the list into blocks of that length and plays a block drawn at random
in each such period for as long as the run lasts: measured days replayed whole, in random order,
keep what a day looks like (a session of several arrivals, then hours of quiet), which gaps drawn
one by one lose. Blocks are counted from `start` up to the block that holds the last `at`, empty
ones between included; such a Source never runs out, so the run needs a `--duration`. On the home-projects loop the gaps made 13% fewer runs than the days do.

A model file can name the measurements instead of holding the list: `replay: {csv:
data/tests.csv, columns: {component: [file, test]}, where: {run: 1}, by: component}` or
`replay: {run: tests.json}`, read relative to the model file.
A model whose every Source is a `replay` list or has a `count`, with no loop, needs no
`--duration`: it runs until the batch is done, and the finishing time is `last_completion`
(in the report's Run table and in `proxim metrics`). `count` cuts a replay list short. A
replayed `priority` (lower goes first) only orders the queue on a connection with `queue:
{discipline: priority}`. A key that is nearly `at`, `work`, `size`, `priority` or `kind` is
refused as a slip; real attributes of such a name go under `attrs:`.

For that suite the CSV has a row per test and run (`run,component,test,duration`), so the
import names the columns: `proxim import csv examples/data/test_suite_tests.csv --column
component=component,test --out tests.json` makes each test its own component
(`test_live::test_x`), `--where run=1` would keep one run, and the import says which columns
it did not use.

A saturated system, where queueing rather than timers sets the latency:
[examples/disk_queue_depth.py](examples/disk_queue_depth.py) models this machine's disk
as a closed loop of N outstanding 4 KiB random reads over a `Server` whose service time is
the measured depth-1 latency. Its parallelism is calibrated on depths 4 to 16 and a
saturating slowdown under overload (`load_factor`) on depth 32; the model then predicts
IOPS and latency at depths 2, 64 and 128, which it never saw, within 6% and 3%. The sweep
is in [examples/data/disk_sweep.csv](examples/data/disk_sweep.csv). That sweep came from a
closed-loop Python benchmark, so the plateau it shows (near 20,000 reads a second) is the
benchmark's own limit as much as the disk's: fio on the same disk reached 90,000 a second at
depth 16. The example shows the method; it is not a statement about the device.

A device whose service time depends on its load:
[examples/disk_depth_sweep.py](examples/disk_depth_sweep.py) works from blktrace captures of fio
at depths 1 to 64 on the same disk. The trace shows no queue in front of the device (it takes
all 64 at once) and its own time rising from 154 us to 465 us, so the model is a `Server` whose
`load_factor` reads `state.busy`, with a `Delay` for the time fio sees outside the device. Fitted
on depths 4, 16 and 64, it predicts depths 2, 8 and 32 within 6.0% on IOPS and 7.0% on time in
the device. The summary per depth is in
[examples/data/disk_blktrace_sweep.json](examples/data/disk_blktrace_sweep.json).

`proxim propose RUN1.json --prefix NAME --sweep RUN2.json RUN3.json ...` does that fit from
the imported captures themselves: given one device at three or more queue depths it adds a
`Server` spec, `<prefix>/<component>-under-load`, with the `load_factor` fitted across them
and the fit's error at each depth. With five depths or more it also tries a slowdown that
levels off and keeps whichever form predicts each capture better from the others (both errors
are printed). One capture alone shows only the depth its workload
reached. Hold a depth out and compare a model against it before trusting the curve. Import the
captures with one `--device MAJ,MIN=NAME` so the specs carry the device's name, not a file's.
Add the fio imports of the same jobs to `--sweep` and the answer also has the time outside the
device as a line in the depth (`load_curve.outside`): the `Delay` for a depth that was not
measured. A fio import records `pass_time` (depth / IOPS), to compare a closed loop's `cycle`
against: `--map components.loop.cycle.mean=job/read:pass_time`. On the sweep above, fitted on
depths 1, 4, 16 and 64, a loop built this way gave depths 8 and 32 within 7.2% on IOPS and
8.2% on time in the device.

A model with no Sink is a closed loop: a `Source` with a `count` (and no `interarrival`) releases a fixed population
that circulates through a `Merge`. Nothing completes, so item latency is empty and the report
says so in a note; read the loop from the device's `throughput` and from the `Merge`'s `cycle`,
the time one item takes to come round again.

`proxim types -v` lists every component type with its ports and parameters (and which are
required); `proxim metrics MODEL.yaml` lists every metric path a run of the model produces.

## Concepts

| Term | Meaning |
|---|---|
| Component | A unit of behavior with named input and output ports, parameters, and collected metrics. |
| Composite | A component whose behavior is an internal topology; children can reference its parameters with `$name`. |
| Item | The thing that flows: job, request, packet, box. Carries `kind`, `priority`, `size`, `work`, `attrs`, history. |
| Connection | Output port to input port, with a queue: capacity, discipline (fifo, lifo, priority, random), block or drop on full. |
| Resource | Shared capacity: exclusive, counted (N slots), processor sharing (rate split among users), with priority and preemption. A counted or exclusive one can keep `shifts`, written like a Server's (`resources: {doctors: {capacity: 2, shifts: [{days: mon-fri, from: '08:00', to: '17:00'}]}}`): a unit going off duty finishes what it holds, and every part that uses the resource waits for the hours. |
| Spec | A named parameter set for a component type with provenance (datasheet, measurement, estimate), stored as YAML. |
| Model | Components, connections, resources. Lossless YAML round trip. |
| Scenario / Experiment | A model plus overrides; N seeded replications per scenario with the same seeds across scenarios. |
| Distribution | constant, uniform, normal (truncated), lognormal, exponential, gamma, Weibull, triangular, Erlang, choice, empirical, scaled; or an expression over item and component state. |

### Component types

| Type | Ports | What it does |
|---|---|---|
| Source | out | Generates items: interarrival distribution, kind, size, work, priority, attrs, count, start; `profile` (24 hourly weights) for a time-of-day pattern, or `schedule: ["07:07"]` (or on some days: `"mon-fri 07:07"`, `"sat,sun 09:00"`) for daily clock times. `burst` emits several items per arrival (a sync pushing many events); `profile` shapes arrivals over the day; `schedule` fires at clock times. `replay` is a list of the items themselves (work, size, priority, kind, attributes, and `at` for the time), in place of `interarrival`. |
| Sink | in | Absorbs items, records end-to-end latency; a batch arriving here completes its members too, each measured from its own creation; can keep items for inspection. |
| Server | in, out, failed | `capacity` parallel servers or a shared resource; `service_time` or `item.work / speed`; priority, preemption (resume or restart); `failure` probability or expression, failed items leave by `failed` (or `out` when unconnected). `shifts` for working hours and `uptime`/`downtime` for breakdowns: see Working hours and breakdowns below. |
| TurnServer | in, out, left | One server shared between groups of items (`by`, the item's kind unless given) that works on one group at a time and stays with it while it has work: a disk head between two places, a lift, a machine with a changeover, a traffic light. `switch_time` is lost at each change; `max_wait` passes the turn to a group whose oldest item has waited that long, `max_stay` and `max_served` end a turn after a time or a number of items while another group waits. `holds` limits each group's line (the rest leave by `left`); `order: round` with `groups` gives a fixed round, and `when_idle: move_on` keeps the server going round when nothing waits (a polling loop). Reports `switches`, `switching_share`, and wait and time for each group. |
| Retry | in, again, gave_up | Asking again after a failure: a failed attempt waits `backoff`, `factor` times longer each time (no longer than `max_backoff`, drawn between 0 and that with `jitter: full`), and goes out by `again`; after `attempts` retries it leaves by `gave_up`. The count is `attrs.tries`. Reports `retried`, `gave_up`, `backoff`. |
| Breaker | in, out, refused; failed, failed_out; passed, passed_out | A circuit breaker: calls pass from `in` to `out`, and what came of each is told by sending it through `failed` or `passed`. After `trip_after` failures in a row it is open for `open_for` and calls leave by `refused`; then half open: `trials` calls go through, and it closes if they all pass or opens again at one failure. Reports `opened`, `reopened`, `closed_again`, `refused`, `share_open`. |
| ProcessorSharingServer | in, out | A bus, link or shared CPU: `rate` divided among items in service, work from `item.work` or `item.size`. `rates: [{for: 2h, rate: 1}, {for: 30m, rate: 0.2}]` changes the capacity over time, round and round (0 stops it). |
| Delay | in, out | Delays every item independently (propagation, pickup latency). |
| Queue | in, out | Explicit buffer with its own capacity and discipline. |
| Seize / Release | in, out | An item takes a unit of a shared resource at the Seize and keeps it through the components that follow until a Release of that resource (a Sink gives back what is still held): a worker slot held while the job uses other things in turn. The Seize reports the wait for the unit. |
| Take | in, out | An item waits until a level holds the amount it needs, takes it and goes on: stock on a shelf, the tokens of a rate limit, what is left of a quota. `amount` is a number, a distribution or an expression over the item (default 1). First come, first served: the one at the head waits for its amount before those behind are looked at. `order: priority` serves the waiting item with the lowest `priority` first, even one that came later; `order: fits` lets the first in line whose amount is there go past one that cannot be met. Reports `taken`, `short` (items that had to wait), `wait` and `queue_length`. |
| Batch / Unbatch | in, out | Collect N items (or a timeout) into one batch item and release them again. |
| Poller | in, out | A cron job, sync timer or polling loop: releases what is waiting only at periodic ticks (fixed schedule, per-tick overhead), one by one or as a batch; optional `uptime`/`downtime` for a machine that is sometimes off; in batch mode reports `batch_size` and `batch_age` (how long the oldest item waited for its run). `take_late`: what arrives during the overhead goes with the tick. `min_age`: a tick releases only once the oldest waiting item is that old (hold events to batch them). `urgent_kinds` with `urgent_period`: a faster check between ticks that looks only for those kinds and, when one is waiting, releases everything waiting (a button that should not wait for a slow poll; a check pays the overhead when it finds one, and `urgent_ticks` counts the checks that did not fall on a tick); an urgent kind does not wait for `min_age` either. An item arriving at the `flush` input (a scheduled job that deals with whatever is pending) takes everything waiting with it as its children and leaves by `flushed`; an Unbatch with `carrier` connected sends that item its own way once the children have left (connect it: without it the carrier ends at the Unbatch and its kind never completes). A flush takes what is waiting even while a tick is in its overhead, and with nothing waiting the item still leaves by `flushed`, with no children. The Poller's `wait` and counts include the items that came by `flush`. Without a `period` nothing leaves by a tick: `flush` must be connected, and only an item arriving there takes what is waiting. |
| FanOut | in, N outs | round_robin, random, weighted, least_loaded, broadcast, by_attr, rules (expressions). |
| Merge | N ins, out | Forwards several inputs to one output. |
| Split / Join | in, out | Fork an item into children and reassemble when all return. |
| Pipeline | in, done / steps, out, failed, superseded | A DAG of steps per job; emits ready steps as items, collects completions, records critical path; a step's `failure` probability fails the job (remaining steps skipped, job leaves by `failed`); a step with `when: {change: [code, docs]}` runs only for jobs whose `change` attribute is one of those, and is otherwise skipped (done at once, no time, no server; what waited on it goes ahead). |
| ExternalCall | in, out, failed | A real implementation standing in for a component: a Python callable or `module:function`, a subprocess speaking JSON lines, or an HTTP endpoint. Timing from the code's reported `duration`, from the wall clock, or from the model. See "Real code in the loop". |
| Composite | mapped | Any internal topology with exposed ports; also definable as a reusable type. |

Fidelity variants: the same type name can have several behavior classes (`fidelity: statistical`
is the default); a spec may carry parameters per fidelity under `models:`.

### Working hours and breakdowns

A Server's own servers (`capacity`) can keep a calendar and can break down. Simulated time 0 is
Monday 00:00.

```yaml
- name: machines
  type: Server
  params:
    capacity: 2
    service_time: {dist: lognormal, mean: 45 min, std: 20 min}
    shifts:
      - {days: mon-fri, from: 06:00, to: 22:00}            # both machines
      - {days: sat, from: 06:00, to: 14:00, capacity: 1}   # one of them
    off_shift: pause          # the job in hand waits for the next shift; the default, finish, completes it first
    uptime: {dist: exponential, mean: 30 h}
    downtime: {dist: lognormal, mean: 2 h, std: 90 min}
    uptime_counts: busy       # wear by working time; the default, clock, counts every hour
    on_breakdown: resume      # or restart: the job starts again after the repair
```

- `shifts` is a list of windows. `days` is a day (`mon`, `Monday`), a range (`mon-fri`, `sat-mon`), a
  list, `weekdays`, `weekends`, or `daily` (the same as leaving it out). Times are 24-hour clock
  times (`08:00`, `17:30`, a bare hour `8`). A window whose `to` is not after its `from` runs
  past midnight (`from: 22:00, to: 06:00`). `capacity` is how many servers that window staffs (the
  Server's own by default, never more); where windows overlap the larger number applies. Outside
  every window nobody is on duty and arrivals wait in the queue.
- `uptime` and `downtime` go together. Each server breaks down on its own; `breakdowns: all` takes
  them down together (a power cut). A repair takes clock time, on shift or off.
- A Server with either setting reports `utilization` as the share of the servers *able to work*
  that were busy, so a desk staffed eight hours a day is full at 1.0 and bottleneck ranking still
  means what it says. `utilization_of_clock` is the share of all servers and all hours, `on_duty`
  the share on shift, `availability` the share in working order, `able` the share able to work (in
  order and on shift, or finishing a job after hours, so it can exceed `on_duty`). `breakdowns`,
  `interrupted` (jobs stopped by a breakdown), `lost_work`, `paused` (jobs stopped by the end of a
  shift), `closures` and `held_over` (items waiting or in hand when the last server went home: they
  wait for the next shift, and that wait is in the wait and latency figures) count what happened.
  The report prints these under "Working time".
- One window is overridden by its number: `--override machines.shifts.0.to=23:00`. A window without
  its own `capacity` follows the Server's; one with it does not, so raising `capacity` alone leaves
  that window as it was.
- `uptime` and `downtime` are knobs for `sensitivity`, and scale like any time:
  `--override 'machines.downtime={scale: 0.5}'`.
- With working hours in a model, a queue left at the end of a run may only be the weekend's. The
  stability check then compares the first measured week with the last, so measure whole weeks
  (`--duration "9 weeks" --warmup "1 week"`); under two weeks it says it cannot tell.
- A Server drawing on a shared `resource` cannot have shifts or breakdowns.

Items need not wait for ever. A Server's `patience` is how long an item stays in its queue before
it gives up (a time or a distribution), `balk_at: 5` turns an arriving item away at once when it finds
five already waiting (`balk_at: 0` turns away every item that cannot be served at once: a loss system),
and `at_closing: clear` sends the queue away when the last server goes off duty where the default
keeps it for the next shift. Those items leave by the Server's `left` port, or leave the model when
nothing is connected there. The Server reports `left`, `left_share` (of its arrivals), `balked` and
`left_wait` (of those that waited), and the report lists them under "Items that gave up". A price on
each one is `per_left` under `costs`. An item that left is not one of the completed, even when `left` leads
to a Sink: it earns no `value`, stays out of the item latency, and is counted as `items.<kind>.left`;
sent on to another Server and served there, it completes like any other. `left_share` is of everything
that arrived, those still waiting included. A Server that draws on a shared resource has `patience`
and `balk_at` too: patience runs while the item waits for a unit of the resource, and `balk_at`
counts the items waiting at that Server.

```yaml
- name: baristas
  type: Server
  params:
    capacity: 2
    service_time: {dist: lognormal, mean: 2 min, std: 1 min}
    shifts: [{days: mon-fri, from: 07:00, to: 15:00}]
    patience: {dist: exponential, mean: 5 min}
    at_closing: clear
```

Arrivals keep hours too. A Source's `hours` are windows written the same way (without `capacity`),
and `interarrival` is then the gap *while open*: the arrival clock stands still when closed.

```yaml
- name: patients
  type: Source
  params:
    interarrival: {dist: exponential, mean: 6 min}       # one every six minutes while the doors are open
    hours: [{days: mon-fri, from: 08:00, to: 18:00}]
```

A `profile` may have 168 weights, an hour-by-hour week from Monday 00:00, in place of 24; with a
profile, `interarrival` is the mean over the whole day or week, open or not.

A Seize has `patience` too: an item that has waited that long for a unit takes its request back
and leaves by `left` (a patient who walks out before a bed is free). A wait's patience is its own:
an item that is served and later comes back to the same queue starts a new one.

A `timeout` on a Server is the other party's patience: how long whoever sent the item waits for the
answer, queue and service together. At that moment the item goes on by `timed_out` (to a retry, a
fallback, a Sink), while the Server still does the work, which is reported as wasted
(`timed_out`, `timed_out_work`). That is what turns a slow dependency into a retry storm: callers
give up and ask again while the callee is still busy with requests nobody waits for.

```yaml
- name: payment
  type: Server
  params: {capacity: 8, service_time: {dist: lognormal, mean: 300 ms, std: 200 ms}, timeout: 2 s}
```

`examples/retry_storm.yaml` is that story whole: a ten-minute slow spell that the callers' retries
turn into a storm lasting to the end of the hour, and a short queue in front that ends it
(`uv run python examples/retry_storm.py`).

A Source makes a mix of kinds with `kinds: {urgent: 0.1, standard: 0.6, minor: 0.3}` in place of
`kind`, and its `priority`, `work` and `size` may be written from the item's own kind and
attributes (`priority: {expr: "0 if item.kind == 'urgent' else 5"}`). A Sink with
`counts_as: lost` is where what did not succeed ends up (failed requests, refused orders): those
items have left, are not among the completed and earn no value.

`examples/machine_shop.yaml` is a shop that takes orders round the clock and works shifts:

```bash
proxim run examples/machine_shop.yaml --duration "8 weeks" --warmup "1 week"
```

Clock times need no quotes in a model file: proxim reads `17:00` as written (plain YAML 1.1 would
make it the number 1020).

### A job made of steps

A `Pipeline` holds each job while its steps run. It sends every step that is ready out of `steps`
as an item of its own, whatever serves it sends it back to `done`, and when the last step is home
the job leaves by `out` (or by `failed`, when a step failed and that port is connected).

```yaml
components:
  - name: pushes
    type: Source
    params:
      interarrival: {dist: exponential, mean: 10 min}
      kind: run
      attrs: {change: {dist: choice, values: [code, docs], weights: [0.7, 0.3]}}
  - name: ci
    type: Pipeline
    params:
      steps:
        - {name: plan, duration: 20 s}
        - {name: build, duration: {dist: lognormal, mean: 6 min, std: 2 min}, deps: [plan], when: {change: code}}
        - {name: test, duration: 12 min, deps: [build], when: {change: code}, failure: 0.05}
        - {name: docs, duration: 3 min, deps: [plan]}
        - {name: gate, duration: 5 s, deps: [test, docs]}
  - name: runners
    type: Server
    params: {capacity: 4}
  - name: green
    type: Sink
connections:
  - {from: pushes, to: ci.in}
  - {from: ci.steps, to: runners}        # steps out to whatever does the work ...
  - {from: runners, to: ci.done}         # ... and home again
  - {from: ci.out, to: green}
```

A step has `name`, `deps` (the steps that must finish first), `duration`, `failure` (a probability),
`attrs` and `kind` for the step item, `when`, and `spec` to take all that from the library. A step
whose `when` does not match the job is skipped for that job: done at once, no runner, and what
depended on it goes ahead. `validate` warns of a `when` that no Source's `attrs` can meet. The
report's "Critical path" table says how often each step lay on the longest chain and how often it
was skipped. The job's own "wait" is not the steps' waits: read those from the step table.
How often each step ran is `components.<pipeline>.steps.<step>.runs`. A step with `chance: 0.8`
runs for that share of the jobs it would otherwise run for, drawn job by job.

To switch a step off for every job, give it `skip: true`, or from the command line
`--override ci.steps.docs.skip=true`: what waited on it goes ahead, as with `when`.

**When a step fails**, `on_failure` says what the job does:

- `stop` (the default): no further step of that job starts. Steps already out at work finish
  first, so the job leaves when the last of them is home, not at the moment of the failure.
- `continue`: only the steps that depended on the failed one, directly or not, are left out; the
  rest run to their end, as a CI run does.

Either way the job leaves by `failed`. Steps that never started are counted as `not_run`, and the
Critical path table shows them; its shares are of the jobs that succeeded.

**When a newer job replaces an older one**, `supersede_by: branch` names a job attribute: a job
arriving with the same `branch` as one still running cancels it. The older job's waiting steps
are taken out of their queues, the ones being worked on are stopped where they are (the Server
reports them as `withdrawn`, and the time already spent as `withdrawn_work`: it stays spent and
is priced), and the job leaves by `superseded`, or leaves the model counted as left, not
completed. A job without the attribute is never replaced. This is a CI run cancelled by a newer
push to the same pull request: `jobs_superseded` and `superseded_after` say how many and how far
in they were, and the report has a "Jobs replaced by a newer one" table. A step's `runs` counts
the times it ran to its end; `cancelled` counts the times it was out, waiting or being worked on,
when its job was replaced. A Sink that receives replaced jobs, or items that gave up, reports them
as `unserved`, not `completed`.

### What a run costs

A model may say what its parts cost and what its items are worth. The run is then priced: nothing
is simulated differently, the same statistics are turned into money.

```yaml
costs:
  currency: EUR                                    # a label, optional
  components:
    machines: {per_hour: 60, per_busy_hour: 12}    # per server
    packing: {per_hour: 28, per_item: 1.5}
  resources:
    runners: {per_hour: 0.48}                      # per slot of a shared resource; per_busy_minute works here too
  items:
    order: {value: 95, holding_per_hour: 0.4}
```

- `per_hour` is paid for each server for each hour it is provided: its hours on shift when the
  Server keeps `shifts`, every hour otherwise. Hours broken down are still paid.
- `per_busy_hour` is paid for each server-hour spent serving (energy, metered machine time).
- `per_item` is paid for each item served.
- `per_waiting_hour` (a component or a resource) is paid for each item for each hour it waits there, and
  nowhere else: the queue at the till has a price, the queue at the warehouse does not. `per_waiting_minute`
  is the same by the minute. An item kind's `waiting_per_hour` prices its wait everywhere.
- `per_left` (a Server) is paid for each item that left it unserved: the sale lost, the call abandoned.
- `per_tick` (a Poller) is paid for every look it takes, whether or not it finds anything: against
  an item's `holding_per_hour`, that is what polling more often buys and costs.
- `per_billed_unit` (a Pipeline with `bill_by: 1 min`) is paid for each unit of each job's running
  time rounded up to whole units, as hosted CI runners are billed: a 10 s job costs a minute, a
  5 min 20 s job six. The Pipeline reports `billed_units` and the unrounded `billed_time`. A failed
  job is billed for what ran, and so is one replaced by a newer job (`supersede_by`), up to the
  moment it was replaced.
- An item kind's `value` is earned when one completes; `holding_per_hour` is paid for each item for
  each hour it is in the system, waiting or in service (counted from the work in progress, so
  items that never finish cost too).
- `waiting_per_hour` is paid only for the time completed items spent in queues, where
  `holding_per_hour` covers service too. A negative `value` is a cost of getting rid of the item.
- A price by the minute is written `per_minute`, `per_busy_minute` (a CI runner at 0.008 a minute
  is `per_busy_minute: 0.008`).
- "Per hour" figures are per clock hour of the measured time, nights and weekends included.
- Overtime is not paid: with `off_shift: finish` the minutes a job runs past the shift are busy but
  not provided.
- A Source or a Sink has no servers, so it takes `per_item` only.
- A Server that draws on a shared `resource` has no servers of its own: price the resource.
- For a figure the run does not carry, an objective may be an expression over metrics:
  `--objective '{expr: "m[\"cost.spend\"] / m[\"items.order.completed\"]"}'`.

The report gains a Cost section, and the run carries `cost.total`, `cost.spend` (capacity and use),
`cost.holding`, `cost.revenue`, `cost.net`, `cost.per_hour`, `cost.net_per_hour`, `cost.per_item` and
`cost.components.<name>.total`, all usable wherever a metric is: `experiment --metric`,
`sensitivity`, `optimize --objective cost.per_hour`. Totals grow with the length of the run, so
compare runs by the per-hour and per-item figures. An amount is overridden like a parameter:
`--override costs.components.machines.per_hour=70`.

```bash
proxim experiment examples/machine_shop.yaml --duration "8 weeks" --warmup "1 week" \
    --sweep machines.capacity=2,3,4 --metric cost.net_per_hour --metric items.order.latency.mean
```

A metric can be a figure of your own, worked out for each run from the others and compared like any
other: `--metric 'per_order=m["cost.spend"] / m["items.order.completed"]'`.

The report of a run has an **Over time** table: the measured time in up to 24 equal spans on round
clock times, with how many items completed in each, how long those took (mean and 95th percentile)
and how many were in the system on average. That is where a queue that builds through the morning,
or a model that never settles, shows. The same figures are `timeline` in the results. With more than one
kind of item each span also says how many of each completed. A run of two weeks or more adds each hour
of the week over all the weeks (`timeline.hour_of_week`), and the report names the hour with most
completed and the slowest.

**Where an amount comes from.** Any amount may be written with its source, and a guess with its
range:

```yaml
costs:
  components:
    runs:   {per_item: {amount: 0.19, source: measured, low: 0.16, high: 0.22, note: token log, two weeks}}
    server: {per_hour: {amount: 0.0082, source: list}}
  items:
    event:  {holding_per_hour: {amount: 0.3, source: assumed, low: 0.05, high: 2}}
```

`source` is `measured` (the system's own records), `list` (a published price) or `assumed`. The
Cost section of the report then sorts the parts by what they cost, with each one's share of the
spend and where its price comes from, and names the guesses that have no range.

**A value that depends on lateness.** `value: {full: 5, until: 5 min, zero_at: 1 h}` is worth 5
when the item is done within five minutes and falls in a straight line to nothing at an hour;
without `zero_at` it is worth nothing at once after `until`. The report shows the share done in
time (the metric `cost.items.<kind>.in_time`).

### What to change, given the costs

`advise` takes the settings that could change and the metric that says how well the system does,
and works from the model's costs. Nobody has to choose an objective or say what a minute is worth
before it is useful:

```bash
proxim advise examples/home_projects.yaml --duration "29 d" --warmup "1 d" \
    --benefit items.event.latency.p50 \
    --space '{brain_poll.period: [60, 120, 300, 600, 1800], droplet_sync.period: [60, 120, 300]}'
```

It runs the model as it is (with any `--override`) and at every setting on the same seeds, and
sorts what it finds:

- **Worth doing whatever the benefit is worth:** the setting that does best among those that cost
  no more than now (within `--tolerance`, 2%), or one that costs less and does no worse.
- **Costs more and does better:** a ladder of steps, each the cheapest way to the next level, with
  what the step costs per month (`--per`), per item, and, when the benefit is a time, what an hour
  of one item's waiting must be worth for the step to pay. A step's cost and gain carry a ± (the
  95% interval over the paired replications): three replications of a month put the first step
  here anywhere from 7 to 10.6, eight of two months within ± 1. The first step is put as a question.
- **Costs less and does worse:** the same ladder downwards.
- **Other things to keep an eye on:** `--watch METRIC` (repeatable; `watch` in Python and the MCP
  tool) reports other metrics beside the benefit in the line about now, the no-regret change and
  every step: another kind of item's wait, a percentile. A name alone is only reported.
  `--watch METRIC=higher` (or `=lower`; `{metric, better}` in Python and the MCP tool) makes it
  count: nothing is then called worth doing unless it leaves every counted metric no worse, and
  the report lists every setting that no other beats on cost, the benefit and all of them at
  once, each with what it gives up against now. Better means beyond a thousandth and beyond what
  chance between the paired runs explains. A limit on one goes in `--constraints`.
- **With the benefit priced:** when the costs give the item a `value` or a holding cost, the
  setting with the best net, run again at both ends of every amount that states a range. It either
  holds at every end, or the report names the amount it depends on, the trade between the two
  answers, and what every answer has in common.

`--constraints '[{metric: items.event.latency.p95, max: 10 min}]'` leaves out every setting that
does not keep to a limit, for the cases where "no slower than" is known and a price is not.

`recommended` (in the JSON and from the MCP tool, with a model that has the change) is the part
that needs no one's judgement: the best net when it holds, else what every answer has in common,
else the change that costs no more.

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

A Composite is a component whose behaviour is an inner topology; its `inputs` and `outputs`
map its own ports onto inner ports, and the rest of the model connects to it like any other
component (inner components are addressed as `stage.a` in overrides and swaps):

```yaml
components:
  - name: stage
    type: Composite
    inputs: {in: a.in}
    outputs: {out: b.out}
    components:
      - {name: a, type: Server, params: {service_time: 1 s}}
      - {name: b, type: Server, params: {service_time: 2 s}}
    connections:
      - {from: a, to: b}
```

### A job that goes round

A Server or Delay can write item attributes when it is done: `set: {done: {expr: "item.attrs['done'] + 1"}}`
(constants and distributions too). With a FanOut on `rules` after it, a job counts its rounds and
goes back to the queue until they are done, as a worker job does that handles one batch and puts
its continuation at the back. A model with such a loop needs a duration, even when the loop ends.
The loop comes back in through a Merge (`inputs: [new, again]`) in front of the Server.
`examples/print_shop.yaml` is a complete model with a held operator, such a loop and a level. An
attribute that is a whole number is drawn with `{dist: choice, values: [1, 2, 3]}`.

### Levels: amounts that build up

`levels: {stored: 0}` at the top of a model declares an amount. A Server or Delay adds to it when
it is done (`add: {stored: {expr: "item.attrs['chunks']"}}`), and any expression reads it as
`levels.stored`, so a service time can grow with what has already been stored. Each level is
reported with its final, mean and highest value, and `levels.stored.final` is a metric. A level
is state: a warm-up does not put it back. `--override levels.stored=500000` starts it part full.

A level with `reset_every` goes back to its start at each multiple of that period, so
`levels.minutes` reads as this period's amount: `levels: {minutes: {start: 0, reset_every: 30 d}}`.
A rule can then stop work when a month's amount is used up
(`rules: [{when: "levels.minutes >= 2000", to: skip}]`); FanOut rules read `levels` and `now` like
any other expression. The run reports what was added in each period (`levels.minutes.periods`).

### Stock, tokens and quotas: waiting for a level

A level can also be taken from. A `Take` holds each item until the level has what it needs:

```yaml
levels: {stock: 6}
components:
  - {name: take, type: Take, params: {level: stock}}              # a buyer waits when the shelf is empty
  - {name: lead, type: Delay, params: {delay: 3.5 h, add: {stock: 10}}}   # a delivery fills it
```

A level that holds only so much takes `max`: `levels: {milk: {start: 10, max: 40}}`. What is added
when there is no room is lost, and reported as `lost` (`levels.milk.lost` is a metric).

With `reset_every`, the level is a quota that comes back: `levels: {calls: {start: 5000, reset_every: 1 h}}`
and a `Take` on `calls` is a client held to 5,000 requests an hour; those waiting go on when the hour
turns. Keeping an amount is priced under `costs.levels`: `stock: {per_unit_hour: 1}` charges each unit
for each hour it is there (reported as unit-hours, part of `cost.spend`). `examples/stockroom.yaml`
is a reorder-point stockroom whose cheapest order size comes out at the textbook square-root figure.

A level can keep itself stocked. With `reorder`, more is ordered when the level and what is already
on its way are at or below `at`, and arrives `lead` later:

```yaml
levels:
  milk: {start: 40, max: 40, reorder: {at: 12, amount: 36, lead: 90 min}}
costs:
  levels:
    milk: {per_unit_hour: 0.05, per_order: 15, per_unit_ordered: 1.0}
```

`amount` is a fixed order; `up_to: 40` orders what brings the level and what is on its way to 40.
`lead` may be a distribution. Orders are reported (`levels.milk.orders`, `.ordered`) and priced by
the order, the unit ordered and the unit lost for want of room (`per_unit_lost`). The rule's figures
are dials: `--sweep levels.milk.reorder.at=8,12,16`. `examples/cafe_milk.yaml` is the whole of it.

The other way round, `collect` takes some away when the level runs high: a full dock, bin or rack.
`collect: {at: 36, down_to: 20, lead: 30 min}` calls a collection when the level, less what is
already to go, is at or above 36; it comes 30 minutes later and leaves 20 (`amount: 16` takes a
fixed amount instead; only what is there can go). Collections are reported
(`levels.rack.collections`, `.collected`) and priced (`per_collection`, `per_unit_collected`), and
the figures are dials like the others. A level may have both rules, as a rack that a truck fills
when it is low and empties when it is high; two rules that would set each other off are refused.

An item whose amount the level can never hold would wait for good, with every item behind it.
`validate` says so when the model's text shows it; otherwise the report's Stability section names
the item stuck at the head of the line. Such items are in no latency figure and no waiting cost.

A loop that a rule ends can carry a whole procedure: `examples/lockdown_generation.yaml` plays a
chess match pair by pair, each pair adding to a level what a sequential test's formula gives it,
until a rule sees the level cross a bound. A model like that, with a `count` on every Source, runs
to its end without a duration.

Several `--sweep` flags on `experiment` are each run on their own, the other settings as the model
has them; add `--grid` for every combination. One key of a distribution can be overridden by its
path (`--override 'limit.amount.weights=[0.95, 0.05]'`), and so can a level's figures
(`levels.milk.max=60`). In an `optimize` space, `step: 2` sets the distance between grid points.

### Allowances: an amount included in each period

A plan that includes 2,000 minutes a month and charges for the rest is an allowance on a level:

```yaml
levels: {ci_minutes: {start: 0, reset_every: 30 d}}
costs:
  allowances:
    ci_minutes: {included: 2000, over_per_unit: 0.008}
```

Only what is added beyond `included` in a period is paid for, at `over_per_unit`; it is part of
`cost.spend`, so `advise` and `optimize` weigh it with everything else. A period the run covers in
part has its share of the included amount, so two days cost what two days cost however the run is
cut. On a level that never resets, the allowance is for the whole run. A Server or Delay fills
the level with `add`; a Pipeline with `bill_by` fills it with `bill_to: ci_minutes` (each job's
billed units). The report has a row per allowance (used, included, over, periods, periods over,
paid), and `cost.allowances.<name>.over`, `.used`, `.periods_over` and `.total` are metrics.
A plan with a flat fee adds `per_period: 60`, paid for each period whatever the use (a part period
pays its share); comparing two plans is then two overrides. For a level that resets, the report
gives what a period had on average, at least and at most, and `levels.<name>.period_mean`,
`.period_max` and `.period_count` are metrics. `reset_every` needs its unit (`7 d`).
The amounts take a source and a range like any other cost
(`over_per_unit: {amount: 0.008, source: assumed, low: 0.006, high: 0.008}`) and are overridden as
`costs.allowances.<name>.included`. `examples/home_projects_ci_allowance.py` puts a real CI's
billed minutes against its plan this way: one run of 40 months gives the share of months over and
the excess a year, for each option.

A level nothing adds to is a named figure of your own: declare `levels: {ink: 0.5}`, write
`levels.ink` in any expression, and change it with `--override levels.ink=1` or
`--sweep levels.ink=0,0.5,2`. A shared resource is changed the same way, as
`resources.operators.capacity`. `proxim validate` reports a misspelt level, a Release of a resource
nothing seized, and a Seize nothing releases.

### Distributions and expressions in YAML

A time, data or count parameter takes a number (base units), a unit string (`"30 s"`,
`"4 KiB"`), a distribution, or an expression:

```yaml
{dist: constant, value: 5 s}
{dist: uniform, low: 0 s, high: 4 s}
{dist: normal, mean: 2 min, std: 15 s, min: 1 min}        # truncated when min/max given
{dist: lognormal, mean: 33 s, std: 12 s}                    # parameterized by mean and std
{dist: exponential, mean: 55 min}
{dist: gamma, shape: 2, scale: 0.3}       {dist: weibull, shape: 8.4, scale: 243}
{dist: triangular, low: 8, mode: 11, high: 21}              {dist: erlang, k: 3, mean: 10}
{dist: choice, values: [robert, kari], weights: [0.6, 0.4]}
{dist: empirical, samples: [1.2, 0.9, 3.4]}                 # or bins + counts
{dist: scaled, base: {dist: exponential, mean: 1}, factor: 0.8}
{expr: "triangular(8, 11, 21) if random() < 0.25 else lognormal(33, 12)"}
```

Expressions see `item`, `state`, `params`, `now`, the math functions and the sampling
functions `normal, lognormal, exponential, uniform, triangular, gamma, random, choice`.
A `Server` exposes `state.queue`, `state.busy` and `state.in_system` while an item starts
service, which is how `load_factor` models slowdown under load; `state.busy` counts the item that
is starting. An item has `id`, `kind`, `created`, `priority`, `size`, `work`, `attrs`, `children`
and `count` (the members of a batch, 1 otherwise); `total(item, 'lines')` adds an attribute up over
a batch's members.

Scenario and override values use the same syntax: `--scenario "fast:brain_poll.period=60 s"`,
`{scale: 0.8}` to scale whatever is there (a number, a distribution or an expression), and
`null` to unset a parameter and fall back to the type's default
(`--scenario "nolock:brain_run.resource=null"`).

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
# The same tools from Python, without a server: proxim.mcp_server.Session; each method is a tool,
# help(Session.<name>) is its description (import_measurements, propose_specs, import_model, run, ...)
uv run proxim-mcp            # stdio; or: uv run proxim mcp -- --max-duration 1e7
```

Claude Code: `claude mcp add proxim -- uv --directory /path/to/proxim run proxim-mcp`.

Tools (46): `list_component_types`, `list_specs`, `get_spec`, `create_spec`, `create_model`,
`import_model`, `import_model_file`, `clone_model`, `swap_component`, `compare_swap`, `export_model`, `describe_model`, `add_component`, `remove_component`,
`add_resource`, `set_costs`, `connect`, `set_parameter`, `validate_model`, `run`, `get_results`,
`get_metric`, `list_metrics`, `analyze_bottlenecks`, `critical_path`, `explain`, `diagram`, `animate`,
`run_experiment`, `compare_scenarios`, `sweep`, `sensitivity`, `optimize`, `advise`,
`import_measurements`, `replay_items`, `propose_specs`, `validate_against_measurements`, `describe_measurements`,
`calibrate`, `calibration_history`, `record_prediction`, `check_prediction`, `list_predictions`,
`save_session`, `load_session`, `list_units`, `status`. Every call is bounded (simulated duration, events, replications, trials, wall time)
so an agent cannot start an unbounded run. Results are referenced by id and sessions can be
saved and reloaded; predictions and calibrations persist in the session's SQLite store.
`import_model_file` resolves a model's `library:` directories relative to the file (`import_model`
takes `base_dir` for the same purpose); `describe_model` summarizes empirical sample lists unless
`full=True`; `calibrate` and `optimize` return a derived `model_id` (named and marked
`derived_from` in `status`) rather than the whole model; `record_prediction` takes a
`result_id` or an `experiment_id` and scenario name. Experiments and sensitivity warn when
replications are below 3.

## Spec library

Built-in specs live in `proxim/library/data/` and user specs in `~/.proxim/library`
(override with `PROXIM_LIBRARY`). A model's own `library:` directories are searched when the
model is loaded; to browse them from the command line pass `proxim specs ... --library DIR`
or `--model MODEL.yaml`. Each spec records its type, parameters (optionally per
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
| gitlab_ci | `GET /projects/:id/jobs` JSON, or a project path to fetch (`proxim import gitlab_ci group/name --limit 400`; `--host` for a server of your own; `GITLAB_TOKEN` for a private project) | job durations, queued_duration, stage, runner |

Given `owner/name` in place of a file, `github_actions` fetches the repository's most recent
runs too (`GITHUB_TOKEN` for a private one). Without a token a GitLab server refuses the list of
a project's jobs even when the project is public, so the jobs are then gathered pipeline by
pipeline (one request each). A refusal is said in words: the status and what usually causes it.

| fio | `fio --output-format=json` | latency distribution per job and direction, IOPS, bandwidth, queue depth |
| blktrace | the text `blkparse -i <device>` prints (`--device 8,0=sda` names a device) | per device and direction: time in the device (D to C), queue time (Q to D), request sizes; the whole device as one component when it has both reads and writes; arrival gaps; IOPS, bandwidth, peak and mean requests in the device |
| iperf3 | `iperf3 --json` | link goodput |
| ping | ping text | round-trip time samples |

To capture a trace (root needed; a privileged container works where sudo does not):

```bash
blktrace -d /dev/sdd -o mytrace &          # stop it with: kill -INT %1
blkparse -i mytrace -o mytrace.txt
uv run proxim import blktrace mytrace.txt --device 8,48=sdd --process fio --out run.json
```

A real disk is shared: journal commits, writeback and other programs put their own bursts and
long writes into the peak and the latency tail. `--process NAME` (repeatable, shell-style
patterns) keeps only the requests those processes queued; `queue_depth` then counts the kept
requests alone and `device_peak_in_flight` says what the device held at most. The run's
metadata lists the processes seen. The queue-to-issue wait of an unsaturated device is a
steady few microseconds of block-layer overhead, not queueing; `compare` marks it negligible
beside the service time.

A blktrace import pairs each request's issue with its completion by device, sector and
direction. Merged bios, requeues, splits, flushes, failed completions and requests cut off by
the ends of the trace are not records; they are counted in the run's metadata, which
`proxim import` and `proxim measurements` print. A stacked device that never issues to hardware
(device-mapper, md) is left out, because the same I/O shows on the device under it. The proposed
`<device>/read` and `<device>/write` Servers each carry the whole device's capacity (the peak
number of requests it held): for one device serving both, use the whole-device spec
(`<prefix>/<device>`), not the two side by side. The `-wait` Delay specs are the measured queue
time; a Server with a capacity already produces that wait by queueing, so use the Delay in place
of the queue or to check it with `proxim compare`, not in front of it.

`propose_specs` fits the standard families to each component's samples (AIC-ranked, with
Kolmogorov-Smirnov statistics), falls back to an empirical distribution when nothing fits,
and emits specs with measurement provenance plus a fit report.

The GitHub Actions importer normalizes step names across action versions
(`Run actions/checkout@<sha>` becomes `actions/checkout`), records the gaps between
runs as an arrival process (`triggers`), and `propose` turns a job's queue wait into a
`Delay` spec (`<prefix>/<job>-wait`) and the arrival process into a `Source` spec.
Spec names are slugs of the measured names; the original name stays in the description.
`propose --save` writes into the library directory named by `PROXIM_LIBRARY` (default
`~/.proxim/library`); set it to a project directory such as `examples/library` to ship
measured specs with a model. Printed output summarizes empirical sample lists; `--full`
prints them. A csv row whose `kind` column says `wait` is recorded as a wait, and a component
with only waits becomes a `Delay` spec.
When arrival records carry instants, `propose` also derives the 24-hour profile
(`--tz-offset -5` for local hours) so the Source reproduces the day/night pattern, and
`--burst-window 60` folds arrivals within 60 s of each other into one arrival with a
`burst` of items, fitted as an empirical distribution of burst sizes (the home-projects
phone pushes 2.15 events per sync on average; without this the model ran the brain 12
times a day against 7.5 measured).
When no parametric family fits (the GitHub API reports whole seconds, so this is
common), the spec carries the measured samples as an empirical distribution.

## Validation loop

From the command line, `proxim compare MODEL RUN.json` reports each matched metric's
predicted and measured value with its relative error and the measured figure's own 95% range
(from resampling the samples it rests on: `measured_low`, `measured_high` and `within_measured`
in the result). A week of a real system is a few dozen samples, and a prediction inside that
range is not shown wrong by them. Fewer than five samples give no range, and a percentile of
samples that take only a couple of values can have a range of no width. `proxim calibrate MODEL RUN.json
--space path=low:high` searches those bounds for the values that reproduce the
measurements. Metrics are matched by component name (a measured component `s` with
durations maps onto `components.s.service.*`, with waits onto `components.s.wait.*`); when
the names differ, name the mapping yourself: `--map components.brain_poll.batch_age.p50=brain-pickup:duration:p50`,
that is `<metric path>=<measured component>:<duration|wait>:<stat>`. A number you measured
yourself goes straight in: `--map last_completion=18.8s` sets a batch's finishing time against a
stopwatch. The Python form is the
same tuple: `{"components.brain_poll.batch_age.p50": ("brain-pickup", "duration", "p50")}`.
`proxim experiment` prints paired differences against the first scenario (mean difference,
confidence interval, p-value), and the JSON form carries them under `comparisons`.

Component names are matched after normalization, so a measured `droplet-build` matches a
model's `droplet_build`, and a measured `job/step` matches that step of a `Pipeline`. When
nothing matches, the error lists the measured names and the model's names side by side.
With a blktrace run and the fio run of the same job, `proxim measurements BLK.json --fio
FIO.json` prints the time fio saw outside the device (its completion latency less the trace's
queue wait and time in the device), which a model needs as a `Delay` beside the device. For a
closed loop it also prints the time of one pass (depth / IOPS) and what of that is outside the
device, which is a little more: fio's latency leaves out the time between a completion and the
next submission. It warns when the two runs do not look like the same job. The
same file gives the same measurement id every time it is imported, from the CLI or over MCP.

`proxim measurements RUN.json` prints a measurement run's components and statistics, and
`proxim metrics MODEL [--filter text]` (or a saved `--save` results JSON) lists every metric
path with its value and unit, which is where `--metric`, `--objective` and `--map` paths
come from. Pipeline steps are addressable as `<pipeline>.steps.<step>.duration` (and
`.failure`) in overrides, scenarios, sensitivity, `--space` and `set_parameter`.

Every compared metric reports `n_simulated`, the number of simulated samples behind the
statistic, and `compare`, `calibrate` and the Python API warn when it is under 30: a 3-day
run of the home-projects loop had 26 pickup samples and its p50 moved 20% between seeds,
which produced a wrong calibration before this warning existed. Several such metrics share one
warning, and a model that ran out of work (one job, a fixed population) is told to try other
seeds, since a longer run would add nothing.

`proxim calibrate` prints the uncalibrated model's error next to the calibrated one and says
when the search did not improve on it. A `--space path=low:high` replaces a parameter with a
constant from that range; `--space path=scale:0.5:2` multiplies whatever is there, so a
fitted distribution keeps its shape.

Calibrations accumulate: `proxim calibrate ... --store calib.sqlite --label "week 12"`
records, for every calibrated parameter, the resolved value after calibration and the spec
the component was built from. `proxim history calib.sqlite [--spec NAME | --path PATH]`
lists them oldest first and shows the drift per spec and parameter (first versus last
calibrated mean), so a spec whose real behaviour has moved stands out before the model
is trusted again (VAL-4). The MCP `calibrate` tool records every calibration the same way
and `calibration_history` reads them back.


`compare_to_measurements` reports per-metric error between a run and a measurement run.
`calibrate` adjusts chosen parameters within bounds to minimize that error. `record_prediction`
stores what the model predicts before you change the real system; `check_prediction` compares
it with measurements taken afterwards. Predictions and experiments persist in SQLite.

## Diagrams and animation

`proxim diagram MODEL` draws the model as a layered, left-to-right SVG: one box per component
with a type icon, its name, the spec it came from, the parameters that matter (interarrival,
service time, delay, period, capacity, failure, routing policy, uptime and downtime) each with a
small sketch of the distribution's shape and its spread, the item kinds it produces or
completes (each kind has its own icon and colour), a Pipeline's step DAG, composites as dashed
groups, shared resources as pills under the graph with dotted links to the components that
hold them, and feedback connections as dashed amber loops. Long chains fold into rows after
eight columns (`--max-columns`). That picture is for checking that the model is the system
you meant before trusting any number from it.

Give it a run (`--duration`, `--results RUN.json`, or a results JSON saved by `proxim run
--save`) and the diagram becomes a picture of the run: components are colored by utilization
(green, yellow, orange, red), the busiest carry a red #1/#2/#3 badge (a shared resource can
be the #1), edges are weighted by flow and labelled with queue lengths and capacities, the
pipeline's most common critical path is highlighted in its DAG, and numbered notes under the
diagram carry what the report would say: warnings, stability flags, the busiest component's
queue and wait, the real code components, latency per item kind at each sink, and for a
timer-bound system how long items wait for the next poll.

```bash
uv run proxim diagram examples/ci_pipeline.yaml --out ci.svg                       # structure
uv run proxim diagram examples/ci_pipeline.yaml --duration "24 h" --out ci.svg     # colored by a run
uv run proxim diagram examples/ci_pipeline.yaml --duration "24 h" --out ci.png     # needs `pip install proxim[png]`
uv run proxim diagram examples/ci_pipeline.yaml --format dot | dot -Tpdf > ci.pdf  # Graphviz
uv run proxim diagram examples/ci_pipeline.yaml --duration "24 h" --out ci.mmd        # Mermaid, also .d2 .excalidraw .drawio
uv run proxim diagram examples/ci_pipeline.yaml --duration "24 h" --render --layout elk --out ci_d2.svg   # drawn by D2
uv run proxim diagram examples/ci_pipeline.yaml --duration "8 h" --animate --out ci.svg --seconds 30   # SMIL animation, no script
uv run proxim diagram examples/ci_pipeline.yaml --duration "8 h" --animate --out ci.html
```

`--animate` writes a self-contained HTML page that replays the run's event log on the same
diagram: items are tokens (shape and colour by kind) that wait to the left of the component
they are queued for, sit inside it while in service, and glide between the two; the node
darkens with the items in service and its corner shows waiting · in service; a poller's box
flashes when it fires. Play, pause, change speed (from the whole run in twenty minutes to
the whole run in three seconds) and scrub through time. `--window "1 h:3 h"` replays one
interval, opening with the items already in flight at its start, and `--max-events` caps
the rows embedded (the first N in the window; the command says how much of the run that
covers). A saved results JSON drives the animation only if it was saved from a run with
`--log-level trace` (the saved JSON then carries the event log). The MCP tools are `diagram` (svg, dot or a text format, optionally
written to a file; with `format: d2`, `render: true`, `layout` and `sketch`) and `animate`
(runs the model with trace logging and writes the page, or with `format: svg` the SMIL
animation).

**Text formats for other tools.** The same picture, with the same names, parameter lines,
utilization colours, bottleneck outline, resources, dotted feedback edges and numbered
notes, can be written as text that other tools render or edit: `--format mermaid` (or
`--out x.mmd`) for anything that renders Markdown (GitHub, Notion, Obsidian, docs sites);
`d2` for D2, which does its own layout and can animate the flowing edges; `excalidraw`
for a hand-drawn-style scene you can open and edit at excalidraw.com; `drawio` for
diagrams.net, whose edges carry its flow animation. Excalidraw and draw.io take proxim's
layout positions, so the picture matches the SVG; Mermaid and D2 lay out themselves. For D2,
`--layout dagre|elk` and `--sketch` are written into the text as its `d2-config` block, and
`--render` hands the text to a D2 engine you have installed and writes D2's SVG: the `d2`
binary, the `d2-svg` command from `npm install -g @d2lang/d2`, or that package under a folder
named by `PROXIM_D2_PACKAGE`. Without one, the error says how to get one. Every
format carries the title, a legend (item kinds and the utilization colours) and the numbered
notes; the pipeline's step DAG becomes a line (levels joined by →, parallel steps by ·) and
the distribution sketches and kind icons become words. Component names that are keywords in
Mermaid or D2 (`end`, `steps`, `style`...) are prefixed `n_` in identifiers only.

**An animation with no script.** `--animate --out ci.svg` writes an SVG whose items move
by SMIL animation, so it plays wherever SVG embeds (most browsers, Markdown viewers that
pass SVG through, some wikis), without HTML or JavaScript: every item appears where it is
created, waits to the left of each component, sits inside it while served and vanishes
when done, with a progress bar along the top. `--seconds` sets the replay length (default
30 s; units allowed); `--window` and `--max-events` work as for the HTML page. It cannot show
live counters or a scrubber, and the file holds one `animateTransform` per item, so a long run
makes a large file; at most 3000 items are animated, and past that the replay stops where the
last animated item appears and the command says so (pick a `--window`). Items still in flight
at the end stay on screen. Use the HTML page for exploring, the SVG for embedding.

**Watching a run live.** `proxim live MODEL --duration "8 h" --speed 60` runs the model paced
to the wall clock (`--speed` is simulated seconds per wall second: 1 is real time, 60 a
simulated minute per second, 0 as fast as the machine goes) and serves the diagram at a local
URL (default port 8765, `--port 0` for a free one) with the same tokens as the replay, moving
as the engine logs each event rather than from an embedded log. The run starts when the first
browser opens the page, so the beginning is not missed (`--no-wait` starts it at once; a
viewer who arrives late starts from the items in flight at that moment). The page shows the
simulated clock, progress against the planned duration, event and completion counts, and
has Pause view (the picture freezes and catches up on resume; the run itself keeps going) and
Stop run (the run ends at its next event and its results cover what ran). When the run ends
the page shows a summary, links to `results.json`, `report.md` and the coloured `diagram.svg`,
and a button that colours the diagram by the run. The command prints the report when the run
ends and keeps serving the page until Ctrl-C (`--exit-when-done` to quit at once; `--save`
writes the results JSON, event log included, so `proxim diagram --animate` can replay it later).
Ctrl-C during the run stops the run (its stop reason reads `stopped`) and keeps serving, so
quitting mid-run takes a second Ctrl-C; Ctrl-C before any viewer has connected just quits. The
server also answers `/status` (JSON: state, simulated time, event count, items that reached a
sink, viewers). Event counts are the model's own: the wake-ups that pace the engine are left out,
so a paced run counts what an unpaced one does. `--swap` works as for `run`, which is the point of pacing: watch
your real code (software in the loop) working inside the simulated system at a chosen
speed, with its wall-clock service times divided by the pacing factor. From Python,
`proxim.live.serve(model, duration=..., speed=...)` returns the server (`url`, `wait()`,
`stop()`, `close()`); the MCP tools are `live` (returns the URL for the person to open and a
`live_id`), `live_status` (progress, and the `result_id` once the run has finished) and
`stop_live`.

```bash
uv run proxim live examples/ci_pipeline.yaml --duration "8 h" --speed 120 --open     # 8 simulated hours in 4 minutes
uv run proxim live examples/home_projects.yaml --duration "2 h" --speed 1 --swap poller='python my_poller.py'
```

[examples/diagrams/](examples/diagrams/) holds the loop model and the CI model drawn from a
run, the packing line's structure, the CI model as Mermaid and as a SMIL animation, and all
three models as D2 (`d2 --layout elk examples/diagrams/ci_pipeline.d2 ci.svg`, or paste one
into https://play.d2lang.com); `ci_pipeline.d2.svg` and `home_projects.d2.svg` are D2's own
renderings of two of them (dagre and ELK layouts).

## Real code in the loop

A system that is hard to test end to end can be simulated around one real piece. Swap a
modelled component for the developer's actual code, keep every connection, and the real code
receives the inputs the model would have produced and feeds its outputs back into the
simulated system. Iterate on the code, rerun, and compare, with the rest of the system
stubbed by the model.

The real implementation can be a subprocess that reads one JSON request per line on stdin
and answers one JSON line on stdout (`examples/real_step.py` is a template), an HTTP endpoint
that takes the request as a POST, an importable `module:function`, or, from Python, any
callable. The request carries the component name, the simulated time and the item (id,
kind, size, attributes, path so far, and for a batch its `children` with their attributes and
`count`); the response may set `attrs` (merged into the item),
`duration` (the simulated service time, so fast code can model slow work and the run stays
faster than real time), `port` or `fail` (route to `failed`), `drop`, or `result`. Without
a reported duration the call's own wall-clock time is used, divided by the pacing factor
under `--realtime-factor`; `timing: model` keeps the stub's timing and takes only the real
code's decisions.

```bash
# one run with the real code in place of brain_run
uv run proxim run examples/home_projects.yaml --duration "7 d" \
    --swap 'brain_run={command: [python3, examples/real_step.py]}'

# the stub and the real code on the same seeds: component error and system-level differences
uv run proxim swap-compare examples/home_projects.yaml --duration "7 d" --replications 3 \
    --swap 'brain_run={command: [python3, examples/real_step.py], record: real_calls.csv}'

# refit the stub from what the real code actually did
uv run proxim import csv real_calls.csv --out real_calls.json
uv run proxim calibrate examples/home_projects.yaml real_calls.json --space brain_run.service_time=scale:0.5:2
```

The swap is an ordinary override, so `--scenario 'real:brain_run={command: [...]}'` puts
the real code in one arm of an experiment, `--swap` is accepted by `run`, `experiment`,
`sensitivity`, `optimize`, `compare`, `calibrate` and `metrics`, a component inside a
Composite is addressed as `pipeline.stage2`, a bare string (`--swap 'step=python3 real.py'`)
is a shell command, and `{type: Delay, params: {...}}` in the same place puts any other
component type there. The real code inherits the stub's `resource` and `capacity` (as
`concurrency`) unless the swap sets them, so it contends for the same locks the model did;
swapping a Source, or a component whose connections use ports the replacement lacks, is
rejected. The run report gains a "Real code in the loop" section (calls, failures, errors,
service and wall times, how each call was timed), the real component has a utilization and
takes part in bottleneck and stability analysis, and a run warns when the real code reported
no `duration` so its service time came from a sub-millisecond wall clock.

### Hardware in the loop

By default real calls are made one at a time, whatever the model's concurrency: right for a
function, wrong for a device, whose behaviour under several requests at once is the thing to
learn. `overlap: true` makes the calls side by side in real time. The run must be paced to the
wall clock (`--realtime-factor 1`); each of the part's `concurrency` slots then calls on its own
thread (a `command` gets one process per slot) while the clock keeps going, and an item leaves at
the simulated moment its call really came back. The device's own queueing is then in the run.

```bash
# a real disk in place of the modelled one, up to 16 requests in it at once
PROXIM_DISK_DIR=/somewhere/with/room uv run proxim run model.yaml --duration "20 s" --realtime-factor 1 \
    --swap 'disk={command: [python3, examples/real_disk.py], overlap: true, concurrency: 16}'
```

`examples/real_disk.py` turns each item into one direct read or one safely stored write on a test
file. `examples/disk_in_the_loop.py` is the whole method on one page: a first-guess simulated
disk, the real disk in its place showing where the guess is wrong, and the simulated disk put
right from what the real one did and checked at loads it was not fitted on.

The disk can be on another machine. `examples/remote_disk_in_the_loop.py HOST FILE` keeps the model
here and makes each slot one `ssh HOST python3 -c <real_disk.py>`, timed on that machine, so the
network is not in the disk's figures. With `PROXIM_DISK_FILE` the part reads a file that is already
there and makes and writes nothing, so nothing is left on the other machine.

A real part can show that the model lacks a part and not a number. A busy spinning disk served a
second user's reads sooner the more of them there were, which no service time gives.
`examples/disk_in_turns.py` models it as a `TurnServer` between the two users, fits it at two rates
and comes within 7% of the real disk's mean at the three it was not fitted on.

A day of a real system's counters can stand in where a test would disturb it. `examples/nomad_data_disk.py`
takes one reading a minute of a disk shared by an indexer and a vector store, finds the store's spells of
heavy reading (62% of the day), fits a shared disk to the first half-day and checks it on the second: the
rate between spells is within 5%, the rate inside them is not (spells differ). Its answer is that indexing
would run about 1.9 times as fast with the store's reading off that disk.

A device on a serial line (a microcontroller, an instrument) stands in for a part with
`device: /dev/ttyUSB0`: one line is written per item and one line read back. `send: "R {size}"`
is the line's text, with the item's `size`, `kind`, `id` and attributes filled in (the JSON request
when not given); `baud` sets the line speed; `timeout` bounds the wait. A JSON reply is read like
any other real part's (`duration`, `attrs`, `fail`); any other reply is kept as text in
`attrs.result`.

`record:` appends one CSV row per real call (component, kind, start, end, duration, wall,
item kind, item id, seed) in the format `proxim import csv` reads, which closes the loop at
component level: the stub is calibrated from the real code it replaced. The file is appended
to, so several replications and runs accumulate; the CLI says so when the file already has
rows, and `calibrate` points at `proxim propose` when a scale alone cannot fit the stub's shape
to the recorded durations. From MCP, `swap_component` derives a model with the real piece,
`run` summaries carry a `real_code` block, and `compare_swap` runs the paired comparison with
the stub's and the real code's failure counts side by side. Errors in the real code stop the
run with the item that triggered them (`on_error: fail` routes such items to `failed` instead
and, with `timeout`, the timeout becomes that call's service time). In-process callables
(`fn`, `python:`) receive the Item object, or `(item, request)` when they take two arguments,
so one handler can serve both the subprocess and the in-process form.

## The whole loop on a real system

`examples/home_projects_loop.py` is the loop this tool is for, run by an agent through the same
tools the MCP server offers, against a system that is really running, without touching it:

```bash
python examples/home_projects_extract.py ~/src/home-projects 2026-12-21 2026-12-26 week.csv   # reads git history only
uv run python examples/home_projects_loop.py week.csv
```

1. **Measure.** The extractor reads the running system's own records (commit times and a status
   file's history) and writes instants and durations, nothing else.
2. **Test the model.** The model was built on 20 November to 20 December. Against the week after:
   the poller's wait still holds (median 205 s modelled, 188 measured), apply runs had slowed
   from 25 s to 36 s, and the droplet's occasional slow commit (a 90th percentile of 47 s) was
   gone (3 s). Mean error 254%.
3. **Refit what drifted.** A factor cannot turn one of those shapes into the other, so the two
   components are proposed again from the week's measurements and set in a copy of the model:
   mean error 4%.
4. **Put a real part in.** With `PROXIM_PROBE_URL` set, the modelled HTTPS hop is replaced by
   real GET requests to the droplet's health endpoint (`examples/real_https_probe.py`: a budget of
   real calls, after which the measured times are handed out again). The real hop took 0.22 s at
   the median where the model has 0.23, and end to end nothing changes: an event waits for the
   next timer either way.
5. **Ask what matters, and try it.** Two settings carry the latency, the brain's poll period and
   the droplet's sync period, about equally; nothing else comes near.

   | brain poll, droplet sync | event to phone, median | 95th percentile | looks a day |
   |---|---|---|---|
   | 5 min, 5 min (now) | 6.0 min | 10.4 min | 574 |
   | 2 min, 5 min | 4.7 min | 8.2 min | 1,006 |
   | 2 min, 2 min | 2.9 min | 4.7 min | 1,440 |
   | 1 min, 1 min | 2.3 min | 7.0 min | 2,880 |

6. **Say what to change, from what the parts cost.** The model carries a cost ledger: a model
   run 0.32 USD at list prices and 60% of apply runs calling the model (the system's token log:
   the share is the same for runs of one event and of several), a briefing 2.15, the droplet 6 a
   month, and an hour of an event's waiting assumed at 0.30 with a range of 0.05 to 2. Per 30
   days the system costs about 128: briefings 65, apply runs 57, the droplet 6. `advise` then says:

   - **Whatever the waiting is worth:** the droplet's sync period from 5 minutes to 1. It costs
     nothing and takes the median from 6.1 to 4.0 minutes. It is in the best setting at both ends
     of every range in the ledger.
   - **The owner's to judge:** the brain's poll period. Polling faster batches fewer events into a
     run, so there are more model runs: 2 minutes instead of 5 costs 10.95 more a month (± 0.98
     over eight paired replications) and gets each of about 750 events there 1.3 minutes sooner
     (1.5 cents an event; it pays when an hour of an event's waiting is worth more than 0.66). 10
     minutes instead of 5 saves 10.01 (± 1.48) and costs 2.8 minutes. The answer depends on that
     worth and, between 5 and 10 minutes, on what an apply run costs (0.16 to 0.22).
   - **Not touched by any timer:** the briefing, the largest cost.

**The same loop on that system's CI**, where the cost is not money but an allowance
(`examples/home_projects_ci.yaml`, `uv run python examples/home_projects_ci_minutes.py`). The
repository is private; GitHub bills each job a whole minute at least and the plan includes 2,000
a month, after which no job starts. That happened on 22 December. Measured again from the run
lists and the last hundred jobs: the model as built had no pull-request runs and a test suite 26 s
shorter than it now is; rebuilt (triggers as whole measured days, steps proposed again), it bills
5.75 minutes a `tests` job where the records have 5.93, and 2,593 a month for the weeks before the
stop where the run lists give 2,635.

| what runs | billed minutes a month | months over 2,000 |
|---|---|---|
| before 23 December: every phone tap runs `invariants` | 2,593 | 98% |
| now: taps skip it | 1,795 (1,388 to 2,268 in four months of five) | 25% |
| now, and `tests` on the pull request only | 1,152 | 0% |
| now, and `tests` on the push to main only | 1,205 | 0% |
| now, and `invariants` on pull requests and daily only | 1,358 | 8% |

So the change the system's developers made halves `invariants` but leaves one month in four
over the allowance, at December's pace of work; running `tests` once for each change instead of
twice is what makes it safe. Which run to keep is theirs to judge (the push run is the one that
publishes a release). Put to `advise` with the `tests` runs, the `invariants` runs and the
deploys all counted, nothing is free, and the eight combinations come out as a list of what each
saving gives up. No real part was put in this loop: nothing in a CI run can be exercised
without spending the minutes the question is about.

What this run changed in proxim: the measurements can be extracted again by a script that is in
the repository; a calibration closes in on its best value after the search (`refine`) and says
when a factor ended at the edge of its range with its targets still off; a Poller's looks have a
price (`per_tick`); a real part can have a budget of real calls; and the costs carry their sources
and ranges, from which `advise` separates what is worth doing in any case from the trade that is
someone's to judge.

## A public project's CI, from its own history

Any public repository's GitHub Actions history can be read with `gh api`, so any public CI can be
modelled from what it actually did. `examples/cpython_ci.yaml` is CPython's "Tests" workflow as it
ran on 23 and 24 December 2026: 300 runs, 12,056 jobs.

```bash
python examples/cpython_ci_fetch.py python/cpython build.yml 3 raw.json   # GET requests only
proxim import github_actions raw.json --out run.json                      # skipped and cancelled jobs are left out
PROXIM_LIBRARY=examples/library proxim propose run.json --prefix cpython-ci --save --jobs-as-steps
proxim run examples/cpython_ci.yaml --duration "8 d" --warmup "1 d"
```

`--jobs-as-steps` proposes each job as a Step, for a Pipeline whose steps are the jobs of a run. A
run is change detection, then the build-and-test jobs side by side on six kinds of runner, then
"All required checks pass". There are three kinds of run: a full one (81%, about 47 jobs), a push
to a maintenance branch (11%, 37 jobs) and a docs-only change (8%, the docs jobs alone). Each step
says which kinds it runs for (`when`) and, where it ran in only some of them, how often (`chance`).

| | measured | model |
|---|---|---|
| time to green, median | 33.1 min | 33.0 min |
| time to green, 90th percentile | 38.0 min | 37.9 min |
| runs that go green (of those not cancelled) | 90% | 90% (fitted) |
| list price of a run | 9.15 USD | 8.96 USD |
| mean wait for a macOS runner | 51 s | 23 s (`components.macos.wait.mean` plus the 3 s pickup) |

What the model says (six replications of a week each):

- **Nothing queues except macOS.** Linux and Windows jobs start within seconds. macOS jobs waited
  51 s on average and up to 20 minutes. A pool of 40, the most this workflow used at once, gives
  23 s and up to 15 minutes: the real limit is shared with other workflows.
- **Four jobs tie for the critical path**: macOS Intel (longest in 22% of runs), iOS
  free-threading (19%), Windows free-threading x64 (14%) and arm64ec (12%). Making the first 20%
  faster buys 0.6 minutes of 33.0; making all four 20% faster buys 3.4.
- **macOS is two thirds of the bill**: 6 of the jobs, 67% of the list price (about 1,641 USD a day
  for 180 runs, which a public repository does not pay).
- **The margin is thin.** Half again as many pushes takes the 90th percentile from 38 to 41 minutes;
  a macOS pool of 30 takes it to 41; both together, to an hour. The median hardly moves in
  either case alone.

Three things in proxim were wrong or missing for this and are fixed: a Pipeline run whose job
failed while its siblings were still running never left the pipeline; a job kept from an earlier
attempt of a re-run has a start before its creation in the API, which read as a wait of minus
fourteen hours; and a job of a reusable workflow, named "Caller / job" by GitHub, was taken for a
step.

### A second one: uv, where the first job decides the rest

`examples/uv_ci.yaml` is astral-sh/uv's `ci.yml` from 294 runs over four days (167 ran to an end;
the others were cancelled by a newer push). Its first job, `plan`, decides which of some 215 jobs
run, so the model has four kinds of run (an ordinary pull request with 56 jobs, a push to main with
122, a pull request that builds release artifacts with 150, a docs change with 20) and every step
says which kinds it runs for (`when`). Dependencies come from the workflow's `needs`; runners from
four providers are 23 pools; GitHub's standard macOS and Windows runners are two shared limits.

| | measured | model |
|---|---|---|
| time to all jobs done, median | 19.1 min | 19.3 min |
| 90th percentile | 26.2 min | 23.4 min |
| runs that go green | 73% | 73% (failure rates scaled) |
| runner-minutes a run | 162 | 154 |

The model column is the mean of six replications of
`uv run proxim experiment examples/uv_ci.yaml --duration "15 d" --warmup "1 d" --replications 6
--metric components.green.latency.p50 --metric components.green.latency.p90 --metric cost.per_item`
(seeds 0 to 5; the green share is `components.green.in_count` beside `components.red.in_count`).
One seed alone is within about 0.3 minutes and two points of these.

What it says:

- **The benchmarks set the pace.** `bench / walltime build` then `bench / walltime on x86_64 linux`
  (6 and 12 minutes) are the longest chain in 65% of runs (they run in four of five). Without the
  three bench jobs the median run is done in 8.4 minutes, not 19 (`--override ci.steps.bench-walltime-build.skip=true`, and the
  same for `bench-walltime-on-x86-64-linux` and `bench-simulated`). They are not required checks: "all required jobs passed" is
  reached after about six minutes.
- **Almost all the waiting was one hour.** 93% of the time jobs spent waiting for a macOS runner in
  four days, and 97% of the waiting for a Windows one, fell on Monday at 15:00 UTC, when 34 runs
  started within the hour. Otherwise jobs start within seconds, in the history and in the model.
- **The macOS limit is five.** No more than five standard macOS jobs of this workflow ever ran at
  once, and a release run asks for eight. Replaying Monday's runs at their real start times, the
  limit alone makes macOS jobs wait 2.9 minutes on average and 14 at the longest; 9.5 and 40 were
  measured, the limit being shared with the organisation's other repositories. A limit of ten
  would cut the modelled wait to under a minute. None of it moves the time to green: the
  benchmarks are longer than any macOS queue.

- **Cancelled runs cost a quarter of the runner time, and cancelling saves another quarter.**
  The example leaves out the 126 runs a newer push cancelled. Replaying all 294 at their real
  start times and branches with `supersede_by: branch` (nothing fitted), the model cancels 126
  runs, half of them within 5.1 minutes (measured: 126, and 6.1), and uses 34,900 runner-minutes
  in the four days where 35,300 were measured, 8,641 of them in runs that were cancelled (8,200
  measured). Had no run been cancelled, the same pushes would have used 43,000. The cancelled
  runs do not explain Monday's queue for macOS runners: with them the modelled waiting rises
  from 13.4 to 14.3 hours, against 43.6 measured. (The replay holds the project's run times and
  branch names, so it is not in the repository; see "Replaying the pushes themselves" below.)

### Replaying the pushes themselves

A fitted arrival process loses what makes runs cancel each other: pushes to one pull request come
in quick succession. The import keeps every workflow run, and `--replay run` prints them as a
Source's list:

```bash
proxim import github_actions raw.json --out run.json
proxim measurements run.json --replay run        # one line a run: at, jobs, branch, event, conclusion, pr
```

```yaml
  - name: runs
    type: Source
    params:
      kind: run
      replay:
        - {at: 0, jobs: 56, branch: fix-lock, event: pull_request, conclusion: cancelled, pr: fix-lock}
        - {at: 212, jobs: 122, branch: main, event: push, conclusion: success}
  - name: ci
    type: Pipeline
    params: {supersede_by: pr, steps: [...]}
```

`pr` is the branch of a pull request's run and is absent from a push, so `supersede_by: pr`
cancels pull-request runs only, the usual `cancel-in-progress` arrangement; `supersede_by: branch`
cancels pushes to a branch as well. `jobs` is how many of the run's jobs ran (0 for a run cancelled
before any did): where a model tells kinds of run apart by an attribute, as the two above do with
`change`, add it to each line from that count. Run the model with no `--duration`: it ends when
the last run does.

Four more things in proxim came out of this one: Pipeline steps that run only for some jobs
(`when`), a job that goes on after a failed step (`on_failure: continue`: without it the model's
runs used a tenth less runner time than the real ones), the wait for a shared resource missing
from the Server that drew on it, and a fetch that gives up on one run GitHub will not list
rather than on all of them.

## Design notes

Every parameter of every component draws from its own random stream (seeded from the run
seed, the component name and the parameter name), so changing one parameter in a scenario
leaves every other draw identical: paired comparisons stay paired.

- Deterministic: same model and seeds give identical results bit for bit (golden test).
  Each component draws from its own random stream, so changing one component never perturbs
  another, which gives common random numbers across scenarios.
- Fast enough: about 345k events per second with 200 components on a laptop, so ten
  million events take under a minute.
- Virtual time by default; `--realtime-factor` paces the clock to wall time so real
  components (`ExternalCall`) that take real time can be mixed in; one that reports its own
  `duration` runs as fast as the simulation does.
- SimPy is confined to `proxim/engine`; a different backend can be added behind the same
  component API.

## License

MIT.
