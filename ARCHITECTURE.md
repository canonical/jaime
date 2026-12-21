# Jaime Architecture

## Overview

Jaime observes Juju units, detects sustained unhealthy states, collects compact diagnostics, and generates structured incident reports. It ships as two charm variants that share one codebase:

- **machine subordinate** (`charms/machine/`) — co-located with the principal on the same host. Reads the principal's workload status from local Juju hook tools (`goal-state`) and collects host diagnostics. It can additionally watch other units on the same machine via the Juju controller API when the operator opts in — see [Monitoring scope](#monitoring-scope).
- **Kubernetes standalone** (`charms/k8s/`) — runs as its own pod and monitors other applications in the same Juju model. Reads workload statuses from the Juju controller API and collects pod logs, events, and metrics from the Kubernetes API.

Both variants are observe-first. AI is used to diagnose and to suggest, never to act: automatic remediation is not implemented, and `mode: act` is blocked until the Phase 8 safety controls exist.

Juju workload status is what opens an incident today. It is not a complete picture of workload health — see [Health model](#health-model).

## High-level architecture

### Machine subordinate

```text
Juju model
└── machine
    ├── principal charm unit
    │   └── application workload (daemon or systemd service)
    └── jaime subordinate unit
        ├── charm event handlers
        ├── principal status monitor (goal-state)
        ├── co-located unit monitor ──► Juju controller API, opt-in
        ├── context collector (host + plan-driven)
        ├── incident tracker
        ├── JSONL audit logger
        ├── report generator
        └── AI provider adapter, optional
```

### Kubernetes standalone

```text
Juju model (one Kubernetes namespace)
├── watched application pods
│   └── workload containers
└── jaime-k8s pod
    ├── charm event handlers
    ├── workload status monitor ──► Juju controller API (Client.FullStatus)
    ├── context collector ────────► Kubernetes API (pods, logs, events, metrics)
    ├── incident tracker
    ├── JSONL audit logger
    ├── report generator
    └── AI provider adapter, optional
```

The k8s charm has no relation to the applications it watches; it is told what to monitor through the `watch-applications` config option.

## Code boundary

The architectural boundary is what matters and is expected to be stable:

```text
shared Jaime code    substrate-independent functionality: incident lifecycle,
                     reports, AI providers, suggestions, audit logging
charms/machine       machine-specific charm and host collector
charms/k8s           Kubernetes-specific charm, pod collector, Kubernetes API
```

The rule is that machine-specific host logic and Kubernetes-specific API logic stay out of the shared incident and business logic wherever practical. "Substrate-independent" means independent of *substrate*, not free of Ops: `core.py` is the shared charm controller layer and deliberately uses the Ops status classes. The genuinely substrate- and Juju-free modules are the ones below it — `incident.py`, `report.py`, `suggest.py`, `diagnostics.py`, `logutils.py`, and `providers/`.

Each concrete charm inherits from `CoreMixin` and `CharmBase`, creates a `StatusTracker`, observes its own events, and implements one substrate hook, used for incident reports, refreshed reports and `generate-report` alike:

```text
_collect_context(unit_name, from_time) -> context dict   # from_time: incident start, or None
```

Two optional hooks, `_substrate_config_error()` and `_prerequisite_error()`, return a blocked-status message; `CoreMixin._on_config_changed` runs them after the shared config checks.

### Current repository layout

The concrete layout below is *implementation and build detail*, not architecture. The directory name, the namespace-package trick, and the vendoring mechanism may all change without affecting the boundary above; a conventional layout such as `packages/jaime/` would be preferable if the repository is ever tidied up.

```text
jaime-package/jaime/        shared code
  core.py                   CoreMixin - providers, secrets, AI pipeline, incident lifecycle
  actions.py                ActionsMixin - the Juju action handlers (mixed into CoreMixin)
  modes.py                  Mode and Provider names
  check_cache.py            short-lived cache of successful provider checks
  incident.py               Incident, Suggestion, UsageMetadata
  principal.py              StatusTracker — persisted per-unit observations
  report.py                 Markdown report generation
  suggest.py                prompt building, response parsing, suggest/act engine
  diagnostics.py            diagnostics plan schema, validation (machine + k8s), persistence
  controller.py             Juju controller API client (used by the k8s charm)
  logging.py, logutils.py   JSONL audit log, log filtering/de-duplication
  redact.py                 secret redaction for report values and free text
  projection.py              bounded, relevance-ranked prompt view of a report (`max-prompt-bytes`)
  providers/                base (shared HTTP + OpenAI-chat plumbing), gemini, openrouter, remote

charms/machine/src/
  charm.py                  machine-specific charm
  jaime/collector.py        host + plan-driven collection

charms/k8s/src/
  charm.py                  k8s-specific charm
  jaime/collector.py        pod collection
  jaime/k8s_api.py          Kubernetes API client

tests/unit/                 shared-library tests (imports only jaime-package)
tests/integration/          live-controller tests (never in the default test path)
charms/*/tests/             charm-specific tests only
```

Tests are split by what they exercise, not by which charm happens to host them.
`tests/unit/` sees only `jaime-package` on its `pythonpath`, which structurally
proves the shared library has no dependency on any charm-local module.
`CoreMixin` is tested once there against a dummy charm rather than duplicated
into both charm suites.

`jaime` is currently a **namespace package** — there is no `__init__.py` in either `jaime-package/jaime/` or `charms/*/src/jaime/`, so Python merges both directories into one `jaime` namespace at runtime. `from jaime.incident import Incident` resolves from the shared code and `from jaime.collector import collect_context` resolves from the charm-local module. At pack time the shared code is copied into the charm directory, because charmcraft's managed build container cannot follow a symlink out of the charm root.

Both charms build for Ubuntu 22.04, 24.04 and 26.04 on both amd64 and arm64,
declared as multi-base platforms in each charm's `charmcraft.yaml`. They pack
with the **uv plugin** (not the older `charm` plugin, which is unavailable on
the 26.04 base); the plugin reads each charm's `pyproject.toml` dependencies
and a committed `uv.lock`, and builds a per-base virtual environment. The
build host can still only produce the architecture it runs on — an amd64
runner packs the three amd64 artifacts, and the arm64 artifacts require an
arm64 or cross-build host.

## Technology Choices

### Juju Charm Framework

Both Jaime charms are implemented with the Ops Framework.

The Ops Framework is responsible for:

- charm lifecycle events
- relation handling
- action handling
- configuration management
- secret integration
- status updates

Business logic should remain outside the charm event handlers where possible to keep functionality testable without a running Juju model. `core.py` is the one deliberate exception: it is the shared charm controller layer and imports the Ops status classes.

### Dependencies

Both charms need `ops`, and both need `websocket-client` for the Juju controller API. The machine charm carries that dependency even in its default configuration, where it never opens a controller connection: the wheel ships in the charm regardless, and paying a small packaging cost is preferable to two divergent requirement sets. Both API clients (Juju controller and Kubernetes) are hand-written against the stdlib rather than pulling in `python-libjuju` or the Kubernetes client library, and neither charm shells out to `kubectl`.

## Core loop

Both charms poll on `update-status`. The machine charm inspects its related principal unit; the k8s charm inspects every unit of every application listed in `watch-applications`. Once a unit name and workload status have been obtained, the incident lifecycle in `CoreMixin._process_unit` is identical for both substrates.

Algorithm:

```text
on update-status:
  identify units to inspect
    machine: principal, plus co-located units per watch-applications
    k8s:     units of watch-applications via Juju controller API

  for each unit, read workload status

  if status is healthy:
    if there is an active incident:
      write incident-recovered event         # debug log only today
      close incident
    continue

  if status is in watch-statuses:
    store first_seen (unhealthy_since) when the episode starts

    if unhealthy duration is below failure-timeout-minutes:
      write still-unhealthy event            # debug log only today
      continue

    if the episode already has an open incident:
      if cooldown-minutes has not elapsed since its last report:
        continue
      collect context and write a refreshed report version for the same incident
      write report-generated event (reason: refresh)
      continue                               # no automatic AI call on a refresh

    collect context (substrate-specific, see below)
    generate Markdown report from the collected evidence
    if collection or report writing failed:
      write incident-report-failed event, open nothing, retry next cycle
      continue
    open the incident: write incident-start and report-generated events

    if mode is suggest and an AI provider is configured:
      send the stored report to the provider
      attach the returned Suggestion and usage metadata to the incident
      write suggestion-generated event

  set the unit status once, from the most severe per-unit result
```

An incident is recorded only once its report is on disk. Recording it first
left an open, "reported" incident with no report whenever collection raised,
and the cooldown then hid it.

One unhealthy episode keeps **one** incident, however long it lasts.
`cooldown-minutes` only paces refreshed report versions of that incident; it
never opens a second one. Rejected: opening a new incident per cooldown period
(the superseded incidents were never closed, and each one cost an LLM call).
Cost: a long episode adds one report file per cooldown period.

Report versions. The first report of an incident is `<incident-id>.md` and is
never rewritten. A cooldown refresh and the `generate-report` action write a new
version, `<incident-id>-<UTC timestamp>.md`. The incident records its latest
version, which `get-suggestion` and `ask` send to the provider, and every turn
records the version it was answered from, so each answer stays tied to its
evidence. A stored suggestion based on an older version is not reused by
`get-suggestion`. Rejected: overwriting `<incident-id>.md`, which destroyed the
evidence earlier turns were based on.

The Markdown report is always generated from collected evidence alone. The
non-AI Markdown report containing that evidence is persisted before the
provider is called. The AI is then given a bounded projection of the stored
report as its input (see "Context evidence and prompt projection"), and its
output is attached to the incident record rather than merged into the report
file. There is no separate raw context bundle: the projection is computed from
the report on the fly, not persisted as a second artifact, and the report
remains the persisted evidence artifact.

Context collection on the machine substrate:

```text
load diagnostics plan
if plan is available and has items in a section:
  collect per-plan context (tail log files, pgrep processes, systemctl show, ss port check, environment set/unset)
else for each empty or missing section:
  collect broad fallback (ps aux for processes, systemctl --failed for systemd, listening ports from the ss output)
collect background context (Juju unit logs, disk usage, memory summary, one socket-statistics collection, firewall rules, charm config, systemd service detail, snap status and failed-service logs)
```

Context collection on the Kubernetes substrate:

```text
resolve the pod for the unit via the unit.juju.is/id annotation
collect per-container logs bounded by sinceTime and tailLines
collect previous-instance logs for containers that have restarted
collect Kubernetes events for the pod
collect CPU/memory usage from metrics-server, if present
summarise the pod (phase, node, conditions, containers with current and last state, init containers, restarts, probes, resources, volumes)
collect the application's Juju config via the controller API
```

Collected log lines are filtered to error/warning lines with a surrounding
context window and then de-duplicated by normalised pattern, so repeated
failures collapse into one entry before anything is sent to an AI provider.

### Report structure

The Markdown report is ordered signal-first, so a reader (or the prompt
projection in 6.1) can stop reading once the incident is understood. Sections
appear in this order, and a section with no data is omitted entirely rather than
rendered empty:

```text
Header: incident id, unit, charm (name/channel/revision/origin/base/version), status, status-message, first-seen, generated
## Executive summary            workload status + status message, errors/warnings, operator-visible config
## Network ports               plan-driven port checks; broad fallback digested to addr:port owner
## Network connections          one ss collection, listening and established
## Firewall rules               iptables, ufw, nftables (when present)
## Log files                    plan-driven log tails
## Processes                    plan-driven, or ps aux as fallback
## Systemd units                plan units, or "Failed systemd units" as fallback
## Environment variables        set/unset only, never values
## Health commands              plan-driven, with exit status and output
-- machine background --
## Snap packages               always-on installed-snap inventory (snap list)
## Snap services               all services, including disabled and inactive
## Failed snap changes          filtered to the failing snap
## Snap logs: <snap>.<app>      failed services only, latest error +/- 10 lines
## Journal (errors/warnings)    journalctl for relevant units, incident window, compact timeline (machine)
## Charm config                 every option of the monitored charm with its value, changed ones flagged
## Available actions            the principal charm's declared actions (machine)
## Charm links                  docs/source/issue URLs from metadata.yaml (machine)
## Disk usage
## Memory
-- k8s instead of the machine background sections --
## Kubernetes pod               containers with current and last state, init containers
## Previous container logs      only for containers that have restarted
## Kubernetes events
## Resource usage (metrics-server)
-- both substrates --
## Recent unit logs             compact timeline: error/warning lines with counts, full-date stamps
```

The header lists the monitored application's charm details next to the unit
name - charm name, channel (track/risk), revision, origin, base and workload
version - so a report says which exact build is being diagnosed. They come from
the Juju controller `FullStatus` application fields (`charm-name`,
`charm-channel`, `charm-rev`, `charm-origin`, `base`, `version`). Availability
is substrate-dependent: the k8s charm always reads them, while the machine
charm only can when `juju-api-user`/`juju-api-password` are configured; when
the data is unavailable the header falls back to the unit line alone.

`## Charm config` is one section for both substrates. It lists every option of
the monitored charm as `name: value`, flags those whose value differs from the
default with `# changed from default (<default>)` and lists them first, so they
survive the 400-option cap. Values come from the controller's `Application.Get`
(k8s always; machine when `juju-api-user`/`juju-api-password` are set); the
machine charm also reads the declared options from the principal's
`config.yaml`. Without controller credentials only the declared defaults are
known, and the section says current values are unavailable instead of implying
they are the live ones. The executive summary repeats only the changed options.

Two rules matter beyond ordering. Environment variables are reported as
set/unset only, because the collector reads Jaime's own hook environment rather
than the workload's, so a value would be misleading as well as a leak. The snap
service sections appear only when a service is in the **failed** state - a plain
`inactive` service is normal for socket-, dbus- and timer-activated units, and
`disabled` means it was administratively stopped, so neither is a fault and
neither fetches logs. The installed-snap inventory (`snap list`) is always shown
when snapd is present, because it is small and tells a reader which runtime is
being diagnosed. Journalctl errors/warnings are sampled for the units that
matter - plan-listed `systemd_units`, failed systemd units, and the host's snap
service units - bounded to the incident time window and a line cap.

The section headings are a **stable contract**, not incidental formatting: the
prompt projection parses them to tier and compact the report, and
`tests/unit/test_examples.py` regenerates the committed example and fails if a
heading changes. `examples/report.md` is generated by `make examples`, never
edited by hand.

### Kubernetes monitoring cycle

Model-wide and controller-wide operations should happen **once per monitoring
cycle**, not once per watched unit:

```text
update-status
    ↓
open one Juju controller connection/login
    ↓
one Client.FullStatus
    ↓
filter watch-applications
    ↓
list/index Kubernetes pods once
    ↓
process watched units
    ↓
close controller connection
```

Two rules follow from this:

- Do not reconnect to the controller, re-authenticate, or re-list all pods for
  each watched unit. Fetch once, index by unit, then iterate.
- Do not cache a live controller WebSocket across hooks. Each hook is a
  separate process, so the connection can only be reused *within* one hook
  execution.

`Client.FullStatus` is fetched at most once per hook and shared by the
prerequisite check, the status fetch and the report header, on both charms. A
failed fetch is remembered for the rest of the hook too, so an unreachable
controller costs one timeout rather than one per caller. Two per-unit costs
remain: `Application.Get` opens one connection per incident report, and
`get_pod_for_unit` lists every pod in the namespace per unit (twice, when the
annotation lookup misses and it falls back to the name convention). With one or
two watched applications the cost is negligible; it grows linearly with the
number of simultaneously unhealthy units. Consolidating it is future work and is
not required for correctness.

### Episodes and the unhealthy timer

Juju's `since` on a workload status means "when this status was last set", not
"when the unit became unhealthy". A charm retrying in a loop re-sets its status
on every hook — often alternating between two watched statuses, or re-setting
the same status with a new message — and each re-set bumps `since`.

Jaime therefore keeps its own anchor, `unhealthy_since`, in the state file:

- it is set from `since` when a unit **enters** a watched status
- it is held steady for as long as the unit stays in **any** watched status
- it is cleared when the unit leaves the watched statuses

An **episode** is a continuous run of watched (or unwatched) observations. The
increment, the open incident, and the cooldown timestamp reset only when the
unit crosses that boundary. Consequences:

- `failure-timeout-minutes` measures real, continuous unhealthiness, so a
  flapping workload eventually reports instead of resetting its timer forever
- flapping does not open a second incident, because the cooldown bookkeeping
  survives a `since` bump
- a long episode keeps one incident; after each cooldown period the report is
  refreshed as a new version of that incident
- the log-collection window starts at `unhealthy_since`, so the causal error at
  the beginning of the failure is inside the collected window

Juju's raw `since` is still recorded, and is reported as `status_since` in the
incident events for traceability.


### Monitoring status text

When a unit is healthy, its active status names the applications actually
resolved as monitored, so an operator can tell a working charm from one that is
configured to watch nothing:

```text
Ready: monitoring postgresql, logrotated
Ready: monitoring ubuntu                  # machine, principal only
Ready: no apps in watch-applications      # k8s, nothing configured
```

- The list is the **resolved** set, not the configured set. A configured
  application with no unit in reach is simply absent, and its absence is the
  signal.
- It is derived from persisted observations intersected with the current
  configuration, not from an in-memory cache, so it is correct in every hook
  (`config-changed`, refresh), not only after an `update-status` cycle.
- The machine charm always monitors its related principal, so it always names at
  least that, even when `watch-applications` is empty.
- The k8s charm names the applications among `watch-applications` that had at
  least one unit. With nothing configured it keeps its existing opt-out text.
- The text appears only in the active state. Waiting, blocked, maintenance and
  open-incident statuses are unchanged.
- With several monitored units the status is set once per cycle from the
  per-unit results, most severe first: blocked, then an open incident, then
  waiting for `failure-timeout-minutes`, then ready. A healthy unit processed
  last must not hide another unit's incident.
- `show-status` lists the same resolved applications. An application removed
  from `watch-applications` disappears from the action, while the tracker keeps
  the observation itself for the incident history.

## Modes

### observe

Default mode.

Jaime may:

- read Juju/local state
- collect logs per diagnostics plan
- write JSONL audit logs
- write Markdown reports
- call the AI provider to generate the machine diagnostics plan

Jaime must not:

- restart services
- modify files outside its own state/report directories
- change charm or system configuration
- run AI-generated remediation commands
- call the AI provider for diagnosis; that starts at `suggest`

### suggest

Same as observe, but Jaime calls the AI provider to produce a diagnosis and a
single suggested remediation command, retrievable with the `get-suggestion`
action. No commands are executed. AI output is purely advisory.

The suggestion is attached to the incident and cached. It is regenerated only
when the operator supplies different `additional-context`, when the
configured model changes, or when `get-suggestion` is run with `force=true`.

### act

**Not implemented, and not part of the current phase.** No command-execution
code ships for it: setting `mode: act` puts the charm in a blocked state.
Assisted remediation is Phase 8 of the roadmap.

When implemented, act mode must use:

- explicit operator intent
- a dry-run parameter, or an equivalent safety control
- strict command and policy allowlisting
- bounded execution
- a structured audit trail
- rollback metadata where practical

## Health model

Jaime distinguishes two health signals:

- **Juju health** — the workload status reported by Juju for a unit.
- **Workload health** — explicit application, host, pod, or diagnostic checks
  collected by Jaime itself.

Juju workload status is Jaime's primary lifecycle signal today. Diagnostic and
workload-health checks provide additional evidence and may in future
independently trigger an incident even when Juju still reports the unit as
`active`.

This distinction is not academic. Testing against AMS showed a workload that
was functionally broken while Juju continued to report the unit as `active`: a
charm only reports what its own hooks observed, so a workload that fails
between hooks, or fails in a way the charm does not check, stays invisible to
Juju.

The intended direction is therefore to widen the trigger from a single signal:

```text
Juju status  ->  incident  ->  diagnostics
```

to a composite health model:

```text
              ┌─ Juju workload status
              ├─ workload/application health checks
Health model ─┼─ machine/system health
              └─ Kubernetes pod/container health
                         ↓
                      incident
                         ↓
                     diagnostics
```

On the machine substrate the raw material for this already exists: the
diagnostics plan's health commands are collected on every incident. On
Kubernetes it would draw on readiness and liveness probe results, container
state, and restart counts. **No additional incident triggers are implemented
today** — this section records the direction so that nothing in the current
design forecloses it.

## Workload status source

The following is the source of the *Juju health* signal — currently the only
thing that opens an incident.

### Machine subordinate

Primary source:

- Juju charm context and hook tools
- subordinate relation context
- `goal-state`, filtered to the units actually related to this Jaime unit

For units it is not related to, the machine charm reads workload status from the
Juju controller API, under the same credential model as the Kubernetes charm.
This is opt-in and off by default — see [Monitoring scope](#monitoring-scope).

#### Monitoring scope

A Jaime machine unit is bounded by what it can physically inspect. Every
collector in `charms/machine/src/jaime/collector.py` reads the local host: unit
logs from `/var/log/juju`, charm config and tracing from
`/var/lib/juju/agents/`, and `df`, `free`, `ps`, `ss`, `systemctl` and the
firewall tables from the machine it runs on.

So a Jaime machine unit monitors only units on its own host. It does not watch
units on other machines, and this is a deliberate limit rather than an
unimplemented feature. Reading an unrelated unit's status from the controller is
easy; producing a truthful report about it is not. The host-wide collectors are
unit-agnostic, so a report for a remote unit would carry *this* machine's disk,
memory, processes and firewall rules as evidence about a workload running
somewhere else. That is worse than not monitoring it: an operator, or an LLM,
would draw confident conclusions from the wrong machine.

Model-wide coverage comes from deploying the subordinate to more principals, and
a cluster-level view comes from Phase 7.1 leader aggregation. Neither requires a
unit to reach beyond its host.

Within that boundary, `watch-applications` selects what to monitor:

| Value | Monitors | Needs controller |
| --- | --- | --- |
| `""` (default) | the related principal only | no |
| `app1,app2` | the principal, plus co-located units of those applications | yes |
| `*` | the principal, plus every co-located unit | yes |

The principal is always monitored. It is the one unit the subordinate is
explicitly related to, it is readable through `goal-state` with no credentials,
and watching it is what the operator asked for by creating the relation.

`goal-state` carries only the workload status name and timestamp, not the
message Juju shows for that status (e.g. "Please initialize OpenBao or
integrate with an auto-unseal provider"). The message is the operator's most
direct statement of what is wrong, so it is captured in the report header and
executive summary. On the machine charm it is read from the controller API and
merged into the principal observation, but only when credentials are
configured (the controller-API paths always have it); without credentials the
message is simply absent. Recovery, waiting and cooldown behaviour are
unchanged.

A configured application with no unit in reach is skipped silently. The unit
status names what is being monitored, and absence from that list is what tells
the operator a name did not match. Treating an unmatched name as a fault would
block a charm that is working correctly, which is wrong whenever an application
is configured before it is deployed.

The default is therefore unchanged from today: an empty `watch-applications`
opens no controller connection and needs no credentials. Credentials are
required only when the value is non-empty, so the zero-config path is preserved
for anyone who does not opt in.

`*` is the explicit "everything I can reach" token. It is spelled `*` rather
than `all` because a Juju application may legitimately be named `all`, while no
application can be named `*`, so the token can never collide with a real name.

This is the same option the Kubernetes charm has, with the same name, the same
opt-in rule and the same meaning: *which applications, among those this unit can
inspect, should it watch*. Only the reach differs, because the substrates
differ. The Kubernetes charm can read any pod in the model's namespace; the
machine charm can read its own host.

Co-located units are resolved from the controller's `Client.FullStatus`, which
is already fetched for their workload status. Each unit carries a `machine`
field, and subordinate units are nested under their principal unit's
`subordinates` map rather than appearing in their own application's `units`.
Jaime reads its own machine from `JUJU_MACHINE_ID`, keeps the units whose
machine matches, and excludes its own unit.

There is no hook-tool route to this, which was verified rather than assumed.
`goal-state` exposes unit-level workload status only between a subordinate and
its principal. Relating a subordinate directly to another subordinate is
permitted by Juju and creates no extra units, but the sibling then appears only
as an *application* entry carrying a *relation* status, which does not change
when that workload fails. The principal sees both subordinates' unit statuses;
neither subordinate sees the other's. Under Juju 3.x a unit's workload status is
not stored on the machine either, so the agents directory cannot supply it. The
controller API is the only source, which the Juju team has confirmed. The
evidence is recorded under Phase 4.

#### Multiple Jaime units on one machine

A machine may host more than one principal unit, and Jaime may be related to
several of them. Juju then places one Jaime unit per principal unit, so two
Jaime units can share a host. With `watch-applications` set, both would monitor
the same co-located units and open duplicate incidents for the same fault,
which means duplicate reports and duplicate LLM calls.

This is a known limitation, not a solved problem. Jaime detects the case and
reports it in its unit status rather than silently double-billing. Deduplicating
properly needs the peer relation introduced in Phase 7.1, so it is deferred to
there.

### Kubernetes standalone

Primary source:

- the Juju controller API (`Client.FullStatus`), filtered by `watch-applications`

A unit's own agent identity lacks the `ModelRead` permission that
`Client.FullStatus` requires, so the operator must supply a dedicated Juju user
with `read` on the model via `juju-api-user` and `juju-api-password`. The
controller address, CA certificate, and model UUID are derived from the unit's
own `agent.conf`; only the credentials are configuration.

Authentication failure is reported as a blocked status. Transient controller
errors are reported as a maintenance status so the charm retries on the next
`update-status`.

### Workload-health evidence, both substrates

Collected as evidence for the report, and the raw material for a future
composite trigger:

- systemd state, journal logs, application logs, diagnostics-plan health commands (machine)
- pod phase, conditions, container restarts, probe definitions, Kubernetes events, metrics (k8s)

Today this evidence explains a failure that Juju already surfaced; it does not
yet decide on its own that a unit is unhealthy.

## AI usage

AI is optional. Every charm must produce a useful report with no provider
configured — the Markdown report is generated from collected evidence alone,
and AI never gates it.

AI is used for:

- generating the machine diagnostics plan on `principal-relation-joined`
- analysing the persisted incident evidence
- identifying likely root causes
- generating advisory remediation suggestions

AI is not used for:

- deciding whether a unit is unhealthy
- executing commands automatically
- receiving unlimited raw logs
- receiving secrets

### Providers

`providers/base.py` defines the provider contract; `gemini.py` and
`openrouter.py` implement it against their REST APIs, and `remote.py` does the
same for any server that speaks the OpenAI Chat Completions protocol (Ollama,
llama.cpp, vLLM, LiteLLM), all using the stdlib only. `base.py` holds the HTTP
transport and the OpenAI Chat Completions request/response handling that
`openrouter.py` and `remote.py` share. Provider connectivity is verified with
`check()` on `config-changed` and again before generation, so a bad token
surfaces as a blocked status rather than a failed incident. A successful check
is remembered on disk for five minutes (keyed by a hash of provider, model, URL
and token), so a chat bot calling `ask` repeatedly does not pay a check round
trip per question. The `remote` provider waits up to ten minutes for an answer,
because a local model can be slow on modest hardware; the hosted providers wait
60 seconds.

`remote` is the local/self-hosted path. Unlike `gemini` and `openrouter` it
does not target a fixed public endpoint: `provider-remote-url` must be set to
the server's OpenAI-compatible root (for example `http://host:11434/v1` for
Ollama) and is required whenever `provider=remote`. No `Authorization` header
is sent when `api-token` is empty, so a token-less local server works with no
secret. Setting `provider-remote-url` with `gemini` or `openrouter` blocks the
charm (it would otherwise be silently ignored); with `provider=none` the value
is left alone, since no provider is used.
Ollama and most self-hosted servers report prompt and completion tokens but no
monetary cost, so `show-usage` records tokens-only for `remote` calls, with
`cost_usd` left unset.

Design decisions: the provider is generic to any OpenAI-compatible server
rather than ollama-specific, so no new provider is needed if the operator
switches local servers. Rejected: naming it `ollama`; defaulting
`provider-remote-url` to a `localhost` value; and reusing `openrouter` with an
overridable base URL, which would force an auth header onto servers that need
none.

The `api-token` and `juju-api-password` options accept a Juju secret URI
(`secret:<id>`, recommended) or a plain string. Tokens are never written to
logs, reports, or prompts.

### Usage accounting

Every LLM call records `UsageMetadata` - model, prompt/completion/total tokens,
and cost when the provider reports it. Entries are appended to a per-unit
`usage_log` in the state file, preserved across incident episodes, and never
cleared by a new episode. The `show-usage` action aggregates them into a global
summary with a per-model breakdown, or filters to a single incident.

The log is bounded: each unit keeps its most recent 200 entries, and older
entries are folded into a per-model running total (`usage_folded`: calls,
tokens, cost). The global summary includes the folded totals, so the totals
and costs stay exact. What is lost is per-incident detail for folded entries:
`show-usage incident-id=...` only sees retained entries, and `total_incidents`
counts incidents with retained entries. Rejected: an unbounded log (every hook
rewrites the whole state file), and dropping old entries (wrong totals).

### Conversational suggestions

Today an incident holds one `Suggestion`, and regeneration replaces it. The
conversational mode makes the diagnosis a dialogue: the operator (or an
external chat bot) asks questions against a stable `incident_id` and gets one
answer per turn, all retained.

- **State.** An incident carries a bounded append-only list of turns, not one
  suggestion. Each turn records an `id` (a per-incident integer incremented
  by one per turn, never reused after pruning), the `question`, the `answer`, parsed
  `commands`, `generated_at`, the `context_hash` (bound to the turn's inputs),
  the report version it was answered from (`report_file`) and `usage`. The
  list is capped at a fixed 20 turns per
  incident (a constant in the code, not a config option); the oldest turns are
  pruned at the cap. Existing incidents without
  a list read as empty. `get-suggestion` keeps its one-shot contract and returns
  the latest turn.
- **Actions.** `ask` (both charms) takes `incident-id`
  (optional; defaults to the current open incident) and `question` (required),
  appends a turn and never overwrites, and returns the turn id, incident id,
  answer, commands and usage. `list-suggestions` returns the conversation for
  an incident. Turn answers are produced only in `suggest` mode; `observe`
  rejects. Nothing is executed: `act` stays gated, so turns are advisory text.
- **Multi-turn context.** `ask` has its own prompt, not the one-shot remediation
  prompt: the stored report, a compact history of the most recent turns
  (answers truncated, suggested commands kept), then the operator's question,
  so the model answers the question instead of forcing a fix command. A
  provider error fails the action with the reason and never blocks the unit.
  The question is redacted like the report before it is sent or stored. Each turn's prompt projection and usage are recorded
  in the audit log (`suggestion-generated` with the turn id), so the
  conversation is reproducible.

Delivery is handled by external chat bots (knowbot, Mattermost, Harvest): a bot
maps a channel thread to an `incident_id` and calls the `ask` action once per
user turn, reading the answer from the action result. No long-lived daemon or
open port is needed.

Design decisions: conversational turns are append-only so the history is
auditable; bounding turns limits both state size and prompt cost. Rejected:
keeping a single mutable suggestion (loses the thread); an unbounded turn
list; an in-charm HTTP listener (a daemon and an open port for no benefit when
a juju-capable bot can run the `ask` action); a chat UI rendered by Jaime
itself (the bots render).

## Data flow

```text
Juju workload status
  machine: goal-state and/or   k8s: Client.FullStatus
           Client.FullStatus
        ↓
Status monitor (StatusTracker)
        ↓
Incident tracker
        ↓
Context collector
  machine ├── plan-driven (log files, processes, systemd units, network, env vars)
          └── background (Juju logs, disk, memory, sockets, firewall, charm config)
  k8s     ├── plan-driven (containers, log patterns, env names, declared ports)
          ├── pod (logs per container, events, metrics, pod summary)
          └── Juju config via Application.Get
        ↓
Filter / de-duplicate / compact
        ↓
Report generator
        ↓
JSONL audit log + Markdown report
```

On the machine substrate a diagnostics plan feeds the collector. It is written to
`/var/lib/jaime/diagnostics.json` on `principal-relation-joined`, either from
the `diagnostics` config option or by asking the AI provider. `config-changed`
applies a non-empty `diagnostics` option immediately, and an invalid one blocks
the unit. Clearing the option after an operator plan was applied regenerates
the plan as on relation-joined. Otherwise `config-changed` never calls the AI
provider, so an unrelated config change costs nothing.

A machine plan is validated against `DIAGNOSTICS_SCHEMA`, the same schema the
generation prompt sends to the provider. The `log_files`, `processes`,
`env_variables` and `network` sections are required (empty lists are fine),
and the declared field types and enums are enforced. An AI-generated plan that
fails validation falls back to an empty plan; an operator plan that fails blocks
the unit. `health_commands` keeps a structural check only; its policy is Phase 8.

On the Kubernetes substrate the same `diagnostics` option holds an
operator-written plan keyed by application name, read from config at collection
time (no file, no AI generation). It selects which containers are collected,
adds log patterns, checks env variable names and reports whether plan ports are
declared in the pod spec. An invalid plan blocks the unit; without a plan, pod
collection is unchanged.

Optional:

```text
Stored report + operator-supplied additional-context
        ↓
AI provider adapter
        ↓
Suggestion (description + remediation command) + UsageMetadata
        ↓
Attached to the incident, returned by get-suggestion
```

The prompt states its rules before the report and repeats the response format
(one `bash` fenced command, only listed actions) after it. A long report can
exceed a small local model's context window, which drops the start of the
prompt; the closing reminder keeps the format rules in view. Commands are parsed
only from `bash`-tagged fences, deliberately: a model that ignored the format
yields no command, never a guessed one.

AI output is never the only record. The non-AI Markdown report containing the
collected evidence is persisted before the provider is called, and the
suggestion references the incident it was generated from.

## Filesystem layout

Runtime paths, identical on both substrates:

```text
/var/lib/jaime/
  status-state.json           per-unit observations, unhealthy_since, incidents, usage log
  diagnostics.json            diagnostics plan (machine only)

/var/log/jaime/
  events.jsonl                append-only JSONL audit log
  events.jsonl.1 .. .5        size-rotated archives, newest first, read by list-incidents
  events.jsonl.<timestamp>    archives moved aside by reset, not read
  reports/
    <incident-id>.md          first report, never rewritten
    <incident-id>-<ts>.md     refreshed report versions
```

The audit log rotates when it reaches 10 MiB, keeping five numbered archives,
so it is bounded at about 60 MiB. `list-incidents` reads the archives with the
live file, so rotation does not hide history; an incident whose
`incident-start` row has aged out of the oldest archive is listed without an
open time.

`report-dir` and `audit-log-path` are configurable. On the machine substrate
these paths live on the host and survive hook and unit restarts. On Kubernetes
they live in the charm container's writable layer and are **lost when the pod is
replaced**, so incident history and usage accounting do not survive a
`juju refresh` or a node eviction.

## Audit events

Written to `events.jsonl`, one JSON object per line, each with a timestamp,
incident ID, and unit name:

```text
incident-start          incident opened, with the workload status message
incident-closed         incident closed by recovery or manual reset
incident-report-failed  collection or report writing failed; nothing opened, retried next cycle
context-collected       context collected, with log line count
report-generated        Markdown report written, with report path and reason (open, refresh, manual)
suggestion-generated    AI suggestion attached, with usage metadata and report file
```

`incident-report-failed` carries no incident id, because no incident was
opened, so `list-incidents` never shows a phantom incident for it.

`incident-closed` is written when a unit recovers and again on a `reset`
action, so closure and duration are part of the durable trail. A `reset`
first appends a closure row for **every** incident still open in the audit
log, not only the tracker's current one — `events.jsonl` is append-only and
remembers incidents that `status-state.json` has already forgotten, so
without the backfill those rows would be reported as open by
`list-incidents` forever. Incidents already closed get no second row. It then
**rotates** the log: the closed history, including the numbered size archives,
is moved to `events.jsonl.<timestamp>` and the configured path restarts empty,
so a subsequent `list-incidents` sees no residual incidents while the
archived trail is retained for forensics. Incidents old enough to predate
the closure event have no `incident-closed` row and are reported as open
until the next `reset`.

A second, more verbose set of lifecycle events is emitted as JSON to the Juju
debug log only, and is **not** part of the durable audit trail:

```text
principal-status-watched      unit entered a watched status
principal-status-cooldown     report suppressed by cooldown-minutes
principal-status-recovered    unit left the watched statuses
incident-opened               incident created, full incident record
```

## Config

Shared by both charms:

```yaml
mode: observe                  # observe | suggest | act (act is blocked)
provider: none                 # none | gemini | openrouter | remote
model: ""                      # defaults to gemini-2.5-flash / ~deepseek/deepseek-v4-flash-latest; remote has no default
api-token: ""                  # secret:<id> or plain string; optional for remote
provider-remote-url: ""        # remote only: OpenAI-compatible /v1 root, required when provider=remote; blocks with gemini/openrouter
watch-statuses: error,blocked
failure-timeout-minutes: 5
cooldown-minutes: 30
log-window-minutes: 30
max-context-lines: 500
report-dir: /var/log/jaime/reports
audit-log-path: /var/log/jaime/events.jsonl
```

Both charms, with a substrate-specific format:

```yaml
diagnostics: ""                # machine: host plan (empty means generate via AI); k8s: plan keyed by application
```

Shared, but with substrate-specific reach:

```yaml
watch-applications: ""         # comma-separated app names; "*" means all reachable
juju-api-user: ""              # Juju user with read on the model
juju-api-password: ""          # secret:<id> or plain string
```

`watch-applications` names the applications to monitor among those the unit can
inspect: any pod in the model's namespace for the Kubernetes charm, units on its
own host for the machine charm. Credentials are required only when the value is
non-empty — the machine charm's default therefore needs none. See
[Monitoring scope](#monitoring-scope).

Monitoring is deliberately opt-in. An empty `watch-applications` means **monitor
nothing** and must never be interpreted as "all applications in the model" —
silently watching everything on install would be a surprising and expensive
default, and on a busy model it would generate reports and LLM calls the
operator never asked for. Model-wide monitoring is requested explicitly with
`watch-applications: "*"`, never inferred from an empty string.

The machine charm always monitors its related principal, whatever
`watch-applications` says. That is not an exception to the opt-in rule but a
consequence of it: relating the subordinate is the opt-in.

## Juju actions

Machine subordinate:

```text
collect-context
generate-report
get-suggestion [additional-context]
ask [question] [incident-id]
list-suggestions [incident-id]
show-status
show-usage [incident-id]
list-incidents [unit]
reset
```

Kubernetes standalone:

```text
show-setup-steps
generate-report
get-suggestion [additional-context]
ask [question] [incident-id]
list-suggestions [incident-id]
show-status
show-usage [incident-id]
list-incidents [unit]
reset
```

`collect-context` is machine-only. All actions are read-only
with respect to the monitored workload. `list-incidents` reads the audit log
and correlates each incident's start, report and closure events, including
the workload status message captured when the incident opened; incidents
with no `incident-closed` row are reported as open.

Future actions:

```text
remediate
show-incident
clear-incident
```

## Acceptance tests

### Machine subordinate

1. Deploy a principal machine charm.
2. Deploy Jaime as a subordinate.
3. Configure the provider and mode **before** relating, since the diagnostics plan is generated on `principal-relation-joined` only.
4. Integrate Jaime with the principal.
5. Simulate or detect an unhealthy principal state.
6. Confirm Jaime records the incident start.
7. Wait for `failure-timeout-minutes`.
8. Confirm the report contains bounded Juju log excerpts, host checks, and plan-driven sections.
9. Confirm Jaime writes a Markdown report.
10. Confirm `get-suggestion` returns a diagnosis and a single command in `suggest` mode.
11. Confirm Jaime performs no remediation in observe mode.
12. With observer credentials configured, set `watch-applications` and confirm `show-status` lists the resolved co-located units and the unit status names them.

### Kubernetes standalone

1. Deploy an application to a Kubernetes model.
2. Deploy Jaime as `jaime-k8s` (the shipped RoleBinding names that ServiceAccount).
3. Apply `jaime-k8s-rbac.yaml` in the model namespace.
4. Create a Juju user with `read` on the model and configure `juju-api-user`/`juju-api-password`.
5. Set `watch-applications` to the application under test.
6. Drive the application into a watched status.
7. Confirm Jaime records the incident start.
8. Confirm the report contains pod summary, Kubernetes events, and container logs. Missing Kubernetes RBAC is reported as a blocked status, not by empty report sections.
9. Confirm `get-suggestion` returns a diagnosis and a single command in `suggest` mode.
10. Confirm Jaime performs no remediation in observe mode.

# Jaime Roadmap

Phase order and the active plan live in `TASKS.md`. A change that alters behaviour, an interface, a config option or a stated boundary is specified under `specs/` before it is implemented, where its decisions, requirements and implementation tasks are recorded.

## Phase 1 – Machine Observe

Deploy Jaime as a machine subordinate charm. Detect unhealthy principal units, collect diagnostics, and generate structured incident reports without modifying the environment.

## Phase 2 – AI-assisted Diagnosis

Integrate AI providers to analyse persisted incident evidence, identify likely root causes, and produce advisory remediation suggestions with a complete audit trail of every call. Nothing is executed.

## Phase 3 – Kubernetes / Multi-substrate Support

Support both a machine subordinate charm and a standalone Kubernetes charm from one codebase, with substrate-independent behaviour factored into shared code.

## Phase 3.5 – Test and tooling hygiene

Adopt the `tests/unit` and `tests/integration` split, move shared-library tests out of the charm suites, repair the root test entrypoints left broken by the Phase 3 restructure, and add lint. Done before CI so the workflow encodes the intended layout rather than the leftovers.

## Phase 4 – Improving user experience

Make both charms pleasant to build, deploy and read output from. Packaging that produces both artifacts without destroying either, Kubernetes deployment that tells the operator what it needs instead of failing silently, consistent configuration across both charms, richer incident reports, and an operator-supplied Kubernetes diagnostics plan scoped to what the Kubernetes API can observe without exec (container selection, log patterns, env variable names, ports), with AI plan generation deferred.

Machine-charm controller access is accepted, having been deferred pending this
decision. The machine charm may authenticate to the Juju controller as an
external client, under the same credential model as the Kubernetes charm, so it
can read the status of units it is not related to — most immediately other
subordinates sharing its host.

The alternative was tried first and does not work. The
`experiment-monitor-subordinates` branch discovered co-located units by
introspecting `/var/lib/juju/agents/` on the local filesystem, and was abandoned:
under Juju 3.x a unit's workload status is not stored on the machine, so
enumerating the agents directory yields names but no health. The Juju team has
confirmed there is no hook-tool route to the status of a unit this charm is not
the subordinate of.

Relating Jaime directly to the other subordinates was tested and rejected. Juju
permits a subordinate-to-subordinate relation through the implicit `juju-info`
endpoint, and it creates no extra units, so the mechanism works. It carries no
health signal. With `logrotated` related to `jaime` and driven to `blocked`:

```text
$ juju status
logrotated/0*  blocked  idle  5.5.5.189  fault

$ juju exec -u jaime/0 -- 'goal-state --format json'
"logrotated": { "status": "joined", "since": "2026-09-23 12:54:47Z" }
```

`joined` is a relation status, and its timestamp is the join time. There is no
`logrotated/0` unit entry at all, and the output was byte-identical before and
after the fault. The principal's view, by contrast, carries both subordinates at
unit level with workload status. A subordinate cannot see a sibling's health;
only its principal can.

A related observation from the same run: Jaime's `goal-state` returned identical
content under both the `principal` and `juju-info` endpoints, listing
`logrotated` under `principal` even though the relation was on a different
endpoint. The `own_principal_units` filter in `_principal_observations` is
therefore load-bearing, not defensive.

A satellite charm holding the controller connection was considered and rejected.
The proposal was to deploy a charm into the controller model, let it read all
statuses, and have Jaime consume them over a relation instead of creating a Juju
user. A unit agent authenticates as `unit-<app>-<n>` and has no privileged API
access regardless of which model it runs in, the controller model being just a
model, so the satellite would need the same `juju-api-user` credentials. It
relocates the credential rather than removing it. The one path to elevated
access, reading the controller machine agent's `agent.conf`, is a deliberate
privilege escalation and is out of bounds.

The useful idea inside it, one controller connection per cycle rather than one
per unit, belongs in Phase 7.1, where the leader can query once and publish to
peers over the existing peer relation, with no new charm.

Shipping a third charm was also considered and rejected: a non-subordinate
`jaime-machine` placed on each machine, monitoring everything on
it. It would have removed the duplicate-monitoring case below by construction.
It was rejected because it weakens clustering. A subordinate's unit topology
mirrors the application it is related to, so relating once gives exactly one
Jaime per principal unit, including units added later. A placed charm mirrors
infrastructure instead: coverage becomes manual, a machine missed at deploy time
yields partial cluster context with no warning, and one unit would aggregate
across unrelated workloads. Phase 7.1 depends on that 1:1 topology.

The access is bounded by reach: a machine unit monitors only units on its own
host, because that is all its collectors can describe truthfully. Watching a
unit on another machine would attach this host's diagnostics to it. See
[Monitoring scope](#monitoring-scope).

What it costs: a credential surface on a charm that previously had none, and a
`websocket-client` dependency shipped on every principal unit. Both are bounded
by keeping the feature opt-in — the default empty `watch-applications` opens no
controller connection and needs no credentials, leaving existing deployments
unchanged.

#### Context evidence and prompt projection

The report is the persisted evidence artifact and the prompt is built from it.
Today the report is sent to the provider verbatim, so prompt size equals report
size and there is no way to keep more evidence without paying for it in tokens.

Decided: **collect and persist more evidence in the report, and optimise only
the prompt.** The two stages have different jobs.

- **Collection and persistence** apply *safety* bounds only: time, lines, bytes,
  timeouts, and redaction. Caps exist to stop a section running away, not to
  judge relevance, so the bounded evidence stays in the report.
- **Prompt projection** applies *relevance*: tiering, digests, cross-section
  de-duplication and a token budget. This is lossy for the prompt, never for the
  report.

One machine-substrate exception is a deliberate report-level compaction, so the
report stays readable: high-volume sections render in compact form rather than
verbatim. Unit logs and journalctl are rendered as a **timeline** (full-date
timestamps, consecutive identical messages collapsed to a `×N` count), and the
broad network-port fallback is rendered as a **digest** (`local-address:port
owner`, header and queue/peer columns dropped). The raw bounded lines are still
what the collectors returned - `collect-context` and report regeneration
reproduce them - and the `context-collected` audit event records the counts, so
this is a rendering choice, not a data loss.

The reasons:

- The report must stand on its own as evidence for a human, and
  `AGENTS.md` requires raw collected evidence to be retained. What an LLM found
  relevant at the time is not a substitute.
- Token cost is incurred only by the prompt. Report size costs local disk, which
  is cheap, so shrinking the report buys nothing and loses evidence.
- An incident cannot be re-collected without waiting for another one. A richer
  report lets the operator re-run `get-suggestion`, with additional context,
  against evidence already on disk.
- The projection is a deterministic function of the stored report and the
  budget, with the projection version recorded alongside it in the audit log, so
  it is reproducible without persisting a second artifact. This requires the
  report to keep stable section headings.

Two categories are still filtered at collection, because sending them raw is
unsafe or unbounded rather than merely expensive: unit and container logs
(error/warning filter plus de-duplication), and secrets. Environment variables
are reported as set/unset only, never by value. Every other secret is redacted
when the report is written (`redact.py`), which cleans both the persisted report
and the prompt, since the prompt is built by reading the report back. Config
values are redacted by option name and Juju type, because a shapeless secret is
invisible to pattern matching; free text (logs, health-command output, snap
logs, the status message) is scrubbed against conservative known-shape patterns.
The marker is `[REDACTED]` and the option name stays visible, so the report keeps
its diagnostic shape. Redaction deliberately avoids high-entropy guessing, which
would erase commit SHAs, UUIDs and IDs. The audit log and the persisted
`status-state.json` are out of scope: a token embedded in a workload status
message can still reach them.

`jaime-package/jaime/projection.py` implements this: `build_projection(report,
budget_bytes)` is a pure function of the report and the budget. A report that
already fits the budget (or a non-positive budget) is returned unchanged, so the
projection is a no-op when there is nothing to bound; that is the common case.
Otherwise it splits the rendered report on its ``## `` headings, classifies each
by the table below, and returns a bounded Markdown string for the prompt.

The budget is a soft target, not a hard cap. Tier 1 sections are always included
and never dropped for budget; in the over-budget case each is capped individually
(4000 bytes), so a prompt whose Tier 1 content alone exceeds the budget is still
sent. Tier 2 sections are included in report order while the remaining budget
allows, and a section that does not fit is named in an omission marker rather
than silently missing. Tier 3 sections are reduced to a short digest (a line
count plus a small, fixed preview) in the over-budget case. A heading not in the
table defaults to Tier 2, so a future report section is budget-gated rather than
silently bypassing the limit. Two headings not in the table are pinned to Tier 1
in the code - "Available actions" and "Charm links" - because dropping either
lets the model invent an action or a URL the suggest prompt explicitly forbids
inventing.

Cross-section de-duplication works at two levels, and only over content that
actually reaches the prompt. Identical lines (after whitespace normalisation)
among the always-included Tier 1 sections are removed outright, which catches
the repeated log line between the executive summary and "Recent unit logs"; a
line is recorded as seen only once it survives its section's own cap, so a
truncated or omitted section never suppresses a later real occurrence. A changed
config option is repeated in a different format between the summary (`` - `name`:
`value` (default: `default`) ``) and "Charm config" (``name: value  # changed
from default (...)``), so line-level dedup cannot catch it; this is matched by
option name instead, dropping the "Charm config" repeat for any option the
summary already named. "Kubernetes events" gets its own section-specific
treatment rather than generic tiering: Warning lines are kept verbatim and
Normal lines are collapsed to one count line, independent of budget.
`max-prompt-bytes` (default 60000, 0 disables projection) configures the budget
on both charms.

Per-source treatment (tiering and digesting apply only when the report exceeds
the budget; a report that fits is sent unchanged):

| Context item | Report (safety cap) | Prompt projection |
| --- | --- | --- |
| unit logs | `max-context-lines`, error/warning filter + dedup | Tier 1 |
| plan log files | per file and total capped | Tier 2 |
| broad processes | `max-context-lines` | Tier 2 |
| broad network ports | `max-context-lines` | Tier 2 |
| socket statistics (`ss`) | bounded raw list | Tier 3 digest |
| firewall rules | `min(max-context-lines, 100)` per table | Tier 3 digest |
| failed systemd units | `min(max-context-lines, 50)` | Tier 1 when non-empty |
| systemd unit detail | one compact line per unit | Tier 1 when failed, else Tier 2 |
| charm config | option count capped | Tier 3 digest |
| health commands | `min(max-context-lines, 100)` per stream | Tier 2 until allowlisted (Phase 8 / TASKS 8.1) |
| environment variables | names and set/unset, never values | Tier 2 |
| plan item counts | per-section item caps | - |
| k8s unit logs | per container and per pod capped | Tier 1 |
| k8s events | fetched, sorted, the event repeat count rendered (`×N`) | Tier 1, Warning lines verbatim, Normal lines collapsed to one count line |
| k8s pod and containers | current and last state, init containers | Tier 1 |
| k8s previous-container logs | bounded, only when restarted | Tier 2 |
| snap status and services | `max-context-lines` | Tier 2 |
| snap list (inventory) | always-on when snapd present, capped rows | Tier 2 |
| journalctl | relevant units, errors/warnings, incident window, line cap | Tier 1 (errors/warnings) |
| failed snap service logs | 3 failed services, latest error ± 10 lines | Tier 1 when non-empty |
| disk, memory | small, capped | Tier 3 digest |

Every collected line additionally carries a per-line byte cap, so one
pathological line cannot defeat a line-count bound.

## Phase 5 – CI/CD, integration tests and CharmHub release

Run all three unit suites and lint on every change, add integration tests that deploy the charms and drive a real fault through to a suggestion, then publish to CharmHub with tracks and channels. CI comes first in the implementation order, ahead of Phase 4, because it is cheap and guards everything after it.

## Phase 6 – Deferred and follow-up work

Work consciously left out of the 0.1.0 release, tracked so it is not lost: a
Kubernetes integration job in CI, release automation, and a small set of Phase
1 leftovers. The prompt budget and compaction projection, designed under
[Context evidence and prompt projection](#context-evidence-and-prompt-projection),
has shipped. The task breakdown is in `TASKS.md` 6.

## Phase 7 – Clustered operation for machine charms

Today a subordinate Jaime unit runs per principal unit, so a multi-unit application produces one independent incident, one LLM call and one report per unit, with no view of the cluster. Elect a leader that aggregates compacted context from its peers, makes a single LLM call per cluster incident, and owns the usage accounting.

Aggregation is keyed by the monitored application, not by the peer set. All units of the Jaime subordinate share one peer relation, including units attached to different principals, so a Jaime related to both `postgresql` and `redis` has all of them as peers. Aggregating the peer set would merge unrelated workloads into one incident.

In a multi-unit application the Jaime application leader owns the single automatic LLM call — for a lone unhealthy unit as well as for a cluster — and followers never call; a single-unit application is unchanged. The leader keeps one application-keyed aggregate entry (mode, member incident ids, the suggestion and its usage) in the peer application databag so it survives a leader change, and `show-status`, `list-incidents` and `show-usage` surface it only on the leader. A follower running `ask`, `get-suggestion` or `list-suggestions` for a leader-owned incident fails with a message naming the leader. Detail, the exact message and the rejected alternatives are in `specs/261030-feature-clustered-operation/`.

This phase also owns deduplication when two Jaime units share a machine. See [Multiple Jaime units on one machine](#multiple-jaime-units-on-one-machine).

Multi-application monitoring is not part of this phase. It landed in 4.3, bounded to a unit's own host, because that is the only scope the machine collectors can report on truthfully. Cross-machine visibility is what leader aggregation provides. See [Monitoring scope](#monitoring-scope).

## Phase 8 – Assisted remediation

Execute operator-approved fixes. Requires command and policy allowlisting, bounded execution, a dry-run or equivalent safety control, a structured audit trail, and rollback metadata where practical. This is what `mode: act` will eventually enable; it is blocked today.

Allowlisting covers **two command-execution surfaces**. The first is `mode: act`, which is blocked until the policy exists. The second is the diagnostics plan: `monitoring_plan.health_commands` are executed by the machine collector **today**, and `validate_diagnostics` checks only their structure. That second surface is a known gap this phase closes; the task breakdown is in `TASKS.md` 8.1.

# Ideas on the roadmap

Unordered and not committed. Recorded so the direction is not lost.

- **Environment hygiene** — detect and safely clean residual resources left behind by charms, applications, or machines, with a focus on reclaiming failed or unprovisioned infrastructure.
- **Knowledge and support** — generate issue reports, identify known failure patterns, and assist operators with troubleshooting and bug filing.
- **Local knowledge engine** — learn from previously observed incidents, reports, and remediation outcomes to provide local recommendations without requiring an external AI provider.
- **Fleet and controller intelligence** — centralized visibility, controller integration, fleet-wide incident analysis, and optional user interfaces for managing multiple Jaime deployments.
- **Composite health model** — let workload-health checks open incidents independently of Juju workload status, since a workload can be functionally broken while Juju still reports `active`. See [Health model](#health-model).
- **Kubernetes state durability** — persist incidents and usage across pod replacement via Juju unit state, which needs no volume, and consider Juju storage or a PVC for generated reports, which are too large for unit state.
- **External artifact sink** — forward the audit log and reports to Loki or object storage rather than relying on pod-local disk.
- **Kubernetes per-cycle consolidation** — one controller connection and one pod index per monitoring cycle rather than per watched unit. See [Kubernetes monitoring cycle](#kubernetes-monitoring-cycle).
- **Audit-log completeness** — write `still-unhealthy` and `incident-recovered` to `events.jsonl`, not only to the debug log.
- **hotsos as an optional diagnostic provider** — machine charm only, opt-in via `enable-hotsos`. hotsos runs against the live host and its short digest is distilled through secret redaction (4.9) and prompt projection (6.1). It is obtained `PATH`-first, otherwise from a pinned, isolated venv under the charm's data directory. Spec: `specs/261105-feature-hotsos-integration/` (in discussion).

