# Changelog

## [Unreleased]

- Add a how-to for running Jaime end to end against a local model served by an inference snap, Ollama or vLLM

## [0.1.2] - 2026-11-03

Jaime 0.1.2 adds a conversational flow (`ask` appends a turn, `list-suggestions`
prints the conversation), a `remote` AI provider for local OpenAI-compatible
servers, the monitored application's charm details in the report header, an
always-on snap inventory with bounded journal sampling in machine reports, and
incident reports that are versioned across cooldown refreshes instead of being
overwritten. It is intended for the `0.1/stable` channel.

### Features

- Add a `remote` provider for any server that speaks the OpenAI Chat Completions protocol (Ollama, llama.cpp, vLLM, LiteLLM). `provider-remote-url` points at the server's `/v1` root and is required with `provider=remote`; `api-token` is optional, with no `Authorization` header sent when it is empty; `remote` has no provider-default model. Setting `provider-remote-url` with `gemini` or `openrouter` blocks the unit. Answers are awaited for up to ten minutes, so slow local models do not time out
- Add the monitored application's charm details to the incident report header - charm name, channel (track/risk), revision, origin, base and workload version - read from the Juju controller `FullStatus`. The k8s charm always includes them; the machine charm does when controller credentials are configured, and omits them otherwise
- Add an always-on snap inventory (`snap list`) and a bounded journalctl sample - errors/warnings only, for the relevant units (plan-listed, failed, and snap service units), limited to the incident time window - to machine incident reports
- Render machine report logs as a compact timeline - full `YYYY-MM-DD HH:MM:SS` stamps, consecutive identical messages collapsed to a `×N` count - for `## Recent unit logs` and `## Journal`, and digest the broad network-port fallback to `local-address:port owner`
- Add a conversational mode: `ask` adds a question/answer turn to an incident without overwriting earlier ones, and `list-suggestions` prints the conversation (the last 20 turns are kept per incident). `ask` can target a closed incident, and needs `incident-id` when several incidents are open
- Add a `force` parameter to `get-suggestion` to regenerate the suggestion instead of reusing the stored one
- Add a `max-prompt-bytes` budget (default 60000, active by default) for the prompt built from the stored report in `suggest`/`act` mode: a report that already fits is sent unchanged; otherwise executive summary, recent logs, journal errors/warnings, failure indicators, pod/container state, available actions and charm links are always included and only individually capped, processes, network ports, plan log files, snap status and health commands are included while the budget allows and named when they are not, and disk, memory, network connections, firewall rules and the charm config dump are reduced to a short digest. The budget is a soft target, not a hard cap. Kubernetes events keep Warning lines verbatim and collapse Normal lines to one count line. A changed config option named in the summary is not repeated in the charm config digest. The report on disk is never bounded by this, only the prompt. `0` disables it

### Improvements

- Kubernetes event lines in the incident report now show the event's own repeat count (`×N`, e.g. a `BackOff` firing 14 times), previously discarded
- Report lists no longer put a blank line after every bullet
- `## Charm config` in the report now lists every option of the monitored charm with its value and flags those changed from the default. It replaces `## Juju application config`. On the machine charm, values need `juju-api-user`/`juju-api-password`; without them the declared defaults are shown
- The suggestion prompt repeats its response-format rules after the report, so small local models that truncate long prompts still answer in the expected format
- Internal refactoring: the shared code is split into smaller modules, the providers share one HTTP implementation, broad exception handlers are narrowed, and the code base is formatted with `ruff format`
- A unit that stays unhealthy keeps one incident for the whole episode. After each `cooldown-minutes` period Jaime writes a refreshed report version for that incident, without an AI call, instead of opening a new incident
- Reports are never overwritten: the first is `<incident-id>.md`, and cooldown refreshes and `generate-report` write `<incident-id>-<UTC timestamp>.md`. `ask` and `get-suggestion` use the latest version, each conversation turn records the version it answered from (`report_file`, also in `list-suggestions`), and a stored suggestion based on an older version is regenerated
- `generate-report` collects context for the incident's own time window, like the automatic report
- The machine `diagnostics` option is applied on `config-changed`, without re-relating; clearing it regenerates the plan. Machine plans are validated against `DIAGNOSTICS_SCHEMA`: the `log_files`, `processes`, `env_variables` and `network` sections are required, and field types and enums are checked
- The audit log rotates at 10 MiB, keeping five numbered archives that `list-incidents` reads; each unit keeps its 200 most recent usage records and folds older ones into per-model totals, so `show-usage` totals stay exact
- `Client.FullStatus` is fetched at most once per hook on both charms
- Machine log files are read from the end with a byte bound instead of being loaded whole, and `snap list`/`snap services` run once per collection
- `context-collected` is now audited on both charms
- `## Charm config` lists up to 400 options instead of 100, so large charms such as postgresql (about 360 options) are shown in full

### Removals

- Remove the machine charm `diagnose` action; `show-status` and `generate-report` cover the same information
- Remove the unreachable act-mode command execution code (`run_act`, `execute_command`); `mode: act` still blocks the unit

### Bug fixes

- Honour `failure-timeout-minutes` on Ubuntu 22.04 (Python 3.10): Juju timestamps with a `Z` suffix and nanoseconds failed to parse, so incidents opened on the first unhealthy observation of any unit read from the controller (every k8s unit, co-located machine units)
- An incident is recorded only once its report is written. A collection failure no longer leaves an open incident without a report; it writes `incident-report-failed` and is retried on the next `update-status`
- With several monitored units, the unit status reflects the most severe one, so a healthy unit processed last no longer hides another unit's open incident or AI error
- `reset` no longer writes a second closure row, with a new close time, for incidents that were already closed
- De-duplicated logs no longer show "... N similar lines omitted" markers under the wrong line, and their counts include run lengths
- Machine port checks only count listening sockets with a matching protocol, and read the full `ss` output, so a busy host or an established connection to the port no longer gives a wrong result
- A malformed health command in the diagnostics plan no longer aborts context collection
- `ask` and `get-suggestion` fail cleanly when `mode` holds an invalid value
- journalctl `--since` is passed in UTC
- Raise the machine charm `ops` requirement to 3.4, the first release with `ops.hookcmds`
- A charm whose `config.yaml` declares a non-mapping option no longer aborts report generation; such options are skipped
- Fix the missing `## Charm config` section in machine reports: the collector tailed `config.yaml` to the last 200 lines, which for a large file severed the top-level `options:` mapping and silently dropped the section. Charm YAML files are now read in full, guarded by a byte cap applied at the call site, and an unparsable-but-present `config.yaml` renders a visible note instead of vanishing

## [0.1.1] - 2026-10-12

Jaime 0.1.1 is a maintenance release and the first published to the
`0.1/stable` channel. The deploy commands in the READMEs and the tutorials now
use `--channel=0.1/stable`.

### Changes

- Exclude stale virtual environments (`venv/`, `.venv/`) and stale `*.charm` artifacts from the packed payload via `.charmignore` in both charm trees

## [0.1.0] - 2026-10-08

Jaime 0.1.0 is the first release to ship both a machine subordinate charm
(`jaime`) and a Kubernetes standalone charm (`jaime-k8s`) from a single
monorepo, with monitor-by-default behaviour, bounded diagnostics, structured
incident records, and optional AI-assisted diagnosis.

### Features

- Add a Kubernetes standalone charm (`jaime-k8s`) that runs as its own pod and monitors other applications in the same Juju model. Statuses come from the Juju controller API via a dedicated read-only user; pod logs/events/metrics come from the Kubernetes API via the pod's in-cluster service account. Monitoring is opt-in via `watch-applications`
- Add a `show-setup-steps` action to the k8s charm that prints the exact setup steps (RBAC, observer user, secrets, `watch-applications`) with model and application names pre-filled
- Block the k8s charm until prerequisites are verified: observer credentials authenticate, every configured application exists, and the service account can read pod logs via the shipped RoleBinding
- Add opt-in controller access to the machine charm so it can watch co-located units it is not related to (`watch-applications` or `*` for all)
- Add a `list-incidents` action to both charms, correlating audit events by incident id and reporting each incident's start, report and close timestamps
- Persist the workload status message ("reason") on the incident and at the top of the report, so operators and the LLM see Juju's own statement of what is wrong
- Add snap diagnostics (failed services only) and systemd service detail to machine reports, and container state (including `CrashLoopBackOff`/`OOMKilled`) to k8s reports

### Changes

- Restructure into a monorepo: a shared `jaime-package/` library, `charms/machine/`, and `charms/k8s/`, each vendoring the library at pack time. `jaime` is a namespace package
- Extract `CoreMixin` with the substrate-independent behaviour (provider wiring, secret resolution, suggest/act invocation, incident lifecycle). Machine charm 835 -> 262 lines, k8s charm 684 -> 188
- Build both charms for Ubuntu 22.04, 24.04 and 26.04 on amd64 and arm64, packed with the `uv` plugin
- List the principal charm's docs/source/issues links and declared actions in the report, and instruct the suggest prompt to base remediation on those official sources only
- Trim repeat noise from incident reports: collapse recurring log blocks to first occurrence plus an omission count, and omit config options whose default is empty
- Bound every collected item in time, lines or bytes, with a per-line byte cap; `max-context-lines` is now a per-item cap
- Report environment variables as set/unset only, never by value
- Change the default OpenRouter model from `deepseek/deepseek-chat` to `~deepseek/deepseek-v4-flash-latest`
- Align the shared config descriptions and defaults between the two charms, with a test covering the shared option set
- Add a GitHub Actions CI workflow (lint + unit matrix + packing), ruff config, and an integration test suite built on `jubilant`
- Adopt the `tests/unit` and `tests/integration` layout; repair the root test entrypoints and `testpaths`

### Bug fixes

- Anchor the incident timer to a Jaime-owned `unhealthy_since` instead of Juju's `since`, which was reset on every hook so the timeout was never reached
- Treat a continuous run of watched statuses as one episode, so flapping statuses cannot produce repeat reports for a single failure
- Fix `show-status` to report every monitored unit instead of overwriting with only one
- Make `collect-context` collect a real bounded context bundle instead of returning a placeholder path

## [0.0.7] - 2026-08-29

`version: "0.0.7"` was introduced alongside the Kubernetes charm, so this entry
covers everything released since 0.0.6.

### Features

- Add a Kubernetes standalone charm (`jaime-k8s`) that runs as its own pod and monitors other applications in the same Juju model. Monitoring is opt-in via `watch-applications` — empty means nothing is monitored, never "all applications"
- Read k8s workload statuses from the Juju controller API (`Client.FullStatus`) using a dedicated read-only Juju user, since a unit's own agent identity lacks `ModelRead`
- Fetch a watched application's live Juju config via `Application.Get`, including which options the operator changed
- Collect pod logs, events, and metrics through the Kubernetes API using the pod's in-cluster service account — no `kubectl` binary
- Ship `jaime-k8s-rbac.yaml` granting read access to `pods`, `pods/log`, `events`, and metrics
- Add AI token usage and cost tracking: one `usage_log` entry per LLM call, preserved across incident episodes, aggregated with a per-model breakdown by the new `show-usage` action
- Add a `get-suggestion` action with an `additional-context` parameter injected into the prompt as authoritative. Suggestions are cached on the incident and regenerated only when that context or the model changes
- De-duplicate repeated log lines by normalised pattern, so a health check failing every few seconds collapses to one entry before reaching the AI provider
- Add socket statistics (`ss -antlup`) and firewall rules (iptables, ufw, nftables) report sections

### Changes

- Restructure into a monorepo: a shared `jaime-package/` library, `charms/machine/`, and `charms/k8s/`, each vendoring the library at pack time. `jaime` is a namespace package, so shared and charm-local modules merge at runtime
- Extract `CoreMixin` (`core.py`) with the substrate-independent behaviour — provider wiring, secret resolution, suggest/act invocation, usage tracking, shared action handlers, and the incident lifecycle state machine. Machine charm 835 -> 262 lines, k8s charm 684 -> 188
- Extract shared log helpers into `logutils.py`
- Pass the Gemini API token as an `x-goog-api-key` header instead of a URL query parameter, to keep it out of proxy logs
- Accept either a Juju secret URI or a plain string for `api-token` and `juju-api-password`
- Write the status state file atomically via a temp file and rename
- Reduce the default `log-window-minutes` from 120 to 30
- Report Juju's raw status timestamp as `status_since` in the incident events, alongside the Jaime-anchored `first_seen`
- Add `status-since` to the `show-status` action output
- Remove dead code: the Ops tracing report section and the unused `UsageMetadata.__add__`
- Sync `ARCHITECTURE.md` and `TASKS.md` with the implemented state. Restructure the roadmap into seven phases, splitting AI-assisted diagnosis (Phase 2, implemented) from assisted remediation (Phase 7, future) and inserting Kubernetes/multi-substrate support as Phase 3
- Document a two-signal health model in `ARCHITECTURE.md`: Juju workload status is the current incident trigger, but a workload can be broken while Juju still reports `active`, so workload-health checks may trigger incidents in future

### Bug fixes

- Anchor the incident timer to a Jaime-owned `unhealthy_since` instead of Juju's `since`. A charm retrying in a loop re-sets its workload status on every hook, which bumps `since` and previously reset the timer, so `failure-timeout-minutes` was never reached and no incident was ever opened
- Treat a continuous run of watched statuses as one episode. Flapping between two watched statuses (e.g. `maintenance` <-> `blocked`) no longer clears the open incident and cooldown, so it cannot produce repeat reports for a single failure
- Start the log-collection window at `unhealthy_since`, so the causal error at the beginning of a failure is inside the collected window
- Persist the observation increment on every observe. Each hook is a fresh process, so writing only on episode change meant the increment was reloaded from disk and never advanced past 2
- Add the missing `Incident` import to the machine charm, which raised `NameError` on every hook
- Stop `config-changed` from overwriting an open-incident display status with a plain "Ready"
- Encapsulate `StatusTracker.reset()` instead of mutating internal state from the charm
- Sort Kubernetes events safely when `lastTimestamp` and `firstTimestamp` are both absent
- Remove the `subordinate` flag from the k8s charm, which is standalone

## [0.0.6] - 2026-07-15

### Changes

- Reduce charm config in report to only option name and default value (YAML parse + extract, drop full raw dump)
- Filter unit logs to error/warning lines with context window (±10 rows) around the last chronological match
- Remove crude `" INFO "/" DEBUG "` substring filter in favour of context-window approach

## [0.0.5] - 2026-07-15

### Features

- Add OpenRouter as a second AI provider with configurable model selection
- Add provider connectivity check (`check()`) for both Gemini and OpenRouter

### Changes

- Log AI provider call results: INFO-level success/failure per provider, DEBUG-level full response
- Improve error messages in diagnostics generation to include the provider name

## [0.0.4] - 2026-07-14

### Features

- Wire diagnostics plan into collector: iterate plan sections and collect per-item data
- Add broad fallback collection when plan is empty or missing (ps aux, ss -tlnp, etc.)
- Add plan-driven Markdown report sections (log files, processes, systemd units, network ports, env vars)
- Add unit tests for plan-driven collection and report sections (23 new tests, 171 total)

## [0.0.3] - 2026-07-14

### Features

- Implement principal status monitoring with goal-state via `StatusTracker`
- Add incident lifecycle model (`Incident` dataclass) with open/close/recovery
- Add bounded context collector (Juju logs, systemd, disk, memory)
- Add plan-driven context collection: iterate diagnostics plan and collect per-section data
- Add Markdown report generation from collected context
- Add structured JSONL audit logging
- Add `show-status` and `reset` actions
- Add suggest/act mode support (gated behind mode config)
- Add test infrastructure (pytest, pyproject.toml, tox.ini, test script)
- Add unit tests for `diagnostics.py`, `providers/`

## [0.0.2] - 2026-07-05

### Features

- Add `diagnostics` config variable for monitoring plan
- Add diagnostics JSON schema and validation
- Add AI-powered diagnostics plan generation on `principal-relation-joined`
- Add Gemini provider using REST API (stdlib only)
- Create `src/jaime/` and `src/jaime/providers/` package structure
- Fall back to empty diagnostics plan when no AI provider is configured

## [0.0.1] - 2026-06-21

### Features

- Initial machine subordinate charm skeleton
- Add `metadata.yaml` for machine subordinate charm
