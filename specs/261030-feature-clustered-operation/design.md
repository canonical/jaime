# Design: Clustered operation for machine charms

Decisions 3 to 7 are this spec's own design calls; Decisions 1 and 2 restate
what `ARCHITECTURE.md` Phase 7 already settled, so the rest of the design has a
stated foundation to build on. Decisions 6 and 7 were added after the
peer-relation spike (below) and settle the publication payload and the rejected
report-fetch alternative. Decisions 8 to 11 were added while planning the first
implementation step: they settle how the automatic LLM call is owned in a
multi-unit application (8), where the aggregate state and its usage live (9),
who may see the aggregate entry (10), and the exact follower rejection message
(11). A worked example of the agreed behaviour follows Decision 11.

## Verified: subordinate peer relation

Before any implementation, a throwaway subordinate charm with a `peers:`
relation was deployed against a 3-unit principal on a real LXD controller, to
confirm the transport this whole spec depends on. Observed:

- each peer unit's `relation-changed` listed the other peer units
  (`peers=['peer-spike/0', 'peer-spike/3']`) — subordinate peer units see each
  other;
- a unit read a peer unit's databag (`relation-get … hello peer-spike/3`);
- a **non-leader** unit read the application databag written by the leader
  (`{"leader": "peer-spike/1"}`) — the application databag is shared and
  survives a leader change;
- `is_leader()` returned true for exactly one unit;
- a unit databag accepted a 128 KB write. (A 256 KB write failed, but that was
  the OS per-argument limit — `bash: Argument list too long` — not a Juju
  databag limit, so the exact Juju ceiling was not reached and does not bind.)

Two consequences carried into the design:

- **Unit names are not 1:1 with principal unit indices** (`/0`, `/1`, `/3`
  here). Always enumerate units; never assume `/<n>`. Decision 5 compares unit
  names, not indices.
- The relation databag is a usable, sizeable transport, so the payload below is
  bounded by choice (compactness, and multiplication by peer count), not by a
  tight Juju limit.

### How it was verified

A minimal subordinate charm was used rather than the real charm, which does not
write to a peer databag yet, so the result reflects Juju's behaviour and not
ours. The charm declares `subordinate: true`, a container-scoped `juju-info`
relation and a `peers:` relation, and on `cluster-relation-changed` logs the
peer units plus each peer's unit databag and the application databag. On a
bootstrapped LXD controller:

```bash
juju add-model jaime-spike
juju deploy any-charm --channel latest/beta --base ubuntu@24.04 -n 3
juju model-config update-status-hook-interval=60s
juju wait-for application any-charm
juju deploy ./peer-spike_ubuntu-24.04-amd64.charm
juju integrate peer-spike any-charm
juju wait-for application peer-spike

# relation id from `juju show-unit peer-spike/0`; then, with REL_ID=<id>:
juju exec --unit peer-spike/0 -- relation-list -r "$REL_ID"
juju exec --unit peer-spike/0 -- relation-get -r "$REL_ID" hello peer-spike/3
juju debug-log --replay --no-tail | grep PEER-SPIKE   # peer events + app databag
```

The application-databag read was observed in the charm's own log (a non-leader
unit logging the leader's `leader` value); `relation-get --app` through
`juju exec` errors with "no unit or application specified", an exec-context
quirk, so it is not used as the evidence. The size probe wrote an N-byte value
with `relation-set`; 128 KB succeeded and 256 KB failed at the OS argument
limit, so the Juju ceiling was not reached.

## Decision 1: aggregation key is the monitored application, not the peer set

Already decided in `ARCHITECTURE.md` Phase 7. All units of the Jaime
subordinate share one peer relation, including units related to different
principals — a Jaime related to both `postgresql` and `redis` has both as
peers. Restated because every later decision in this spec depends on it.

Rejected:

- **Aggregate the raw peer set.** Merges unrelated workloads (`postgresql` and
  `redis`) into one incident whenever they happen to share Jaime peers.

## Decision 2: continuous one-way publication, not request/response

Each unit publishes its bounded, unit-specific payload (Decision 6) and its
incident state to its own side of the peer relation on every monitoring cycle,
unconditionally — it does not
wait to be asked, and the leader does not request data from a specific peer.
The leader aggregates by reading whatever is currently in the databag when it
needs to.

Rejected:

- **Request/response over the peer relation.** Juju relation data is not a
  synchronous channel: a "request" would need a separate hook round-trip
  (follower sets a request key, leader's `relation-changed` fires, leader
  writes a response key, follower's `relation-changed` fires again), adding
  multi-hook latency and failure modes for no benefit over always-on
  publication.

This decision is why Decision 3 (below) does not need a request/response
protocol either — the leader already has the most recent thing each peer
published, continuously, without asking.

## Decision 3: no explicit aggregation-window wait

The leader aggregates from whatever is currently in the peer relation databags
at the moment it needs to act for a cluster incident — it does not wait for a
fixed window or a missed-cycle count before proceeding. A peer that has not
published recently is marked explicitly as stale (using that peer's own
last-published timestamp) in the aggregated context and the report, rather
than silently omitted or used to block the leader.

"Recently" is the peer's own `failure-timeout-minutes` (already configured,
already per-unit) multiplied by a small constant (proposed: 2×), used only to
decide the stale/fresh label — never to block aggregation.

Rejected:

- **A fixed wait before aggregating.** `update-status` cadences are
  independent per unit and not controlled by Jaime, so any fixed wait is
  either too short for a legitimately slow peer or needlessly delays the
  common case where every peer already published this cycle.
- **A missed-cycle counter per peer.** Requires the leader to track cycle
  counts per peer across restarts and leader changes — state for a problem
  Decision 2's continuous publication already avoids: the leader never needs
  to know how many cycles a peer missed, only how old its last contribution is.

## Decision 4: a follower rejects, it does not proxy or answer alone

`ask`, `get-suggestion` and `list-suggestions`, run on a follower for a
leader-owned incident — `single` or `cluster` (Decision 9) — fail with an
actionable message naming the current leader unit and printing the command to
re-run the action there (the exact message is Decision 11). The operator (or a
chat bot, per 4.15) re-runs the action against that unit.

Rejected:

- **Follower proxies to the leader and returns its answer.** Needs the same
  synchronous request/response Decision 2 rejected, across unit boundaries
  rather than within one relation; Juju actions do not give charm code a way
  to block a running action on another unit's next hook.
- **Follower answers independently from its own local context.** Produces a
  second LLM call and a second, possibly inconsistent, answer for the same
  cluster incident — exactly the duplicated cost and duplicated view this
  phase exists to remove.

## Decision 5: same-machine dedup by lexical unit-name order

When two Jaime units share a machine and both resolve the same co-located unit
as monitored (the 4.3 "detect and report" case), the unit with the
lexicographically lower name acts (opens the incident, collects, reports); the
other stands down and says so in its own unit status. Both units compute this
independently from data each already has in the peer relation (their own unit
names, and the co-located-unit resolution each already performs for 4.3) — no
election round-trip is needed.

The election is scoped to peers that actually watch one of the same co-located
units. A co-located Jaime peer counts only when its published `monitored_apps`
(Decision 6) intersects the applications of the units this unit resolves
co-locatedly; a peer that watches a disjoint set — or has not published yet —
does not make this unit stand down. Otherwise a higher-named unit would stand
down for a peer handling a different application and close incidents for a unit
no one then watches. For the same reason a standing-down unit retires only the
incidents whose application the acting peer is known to watch, not every
co-located unit it had been following.

A unit that stands down also **retires** any incident already open for a
co-located unit it no longer acts for: filtering the observation stops new
incidents, but one opened before the relation formed, or before a lower-named
peer appeared, would otherwise stay open in the tracker and keep being published
as a fresh member. Closing it keeps the leader's member set correct; if the unit
is still unhealthy when this unit resumes acting, a new incident opens then.

Rejected:

- **An explicit election protocol (claim/ack over the relation).** Adds a
  multi-hook handshake for a choice that is already fully determined by data
  both sides already have.
- **Lowest machine-wide leader always wins.** Conflates this phase's two
  distinct dedup problems — "two Jaime units, same machine, same watched unit"
  (this decision) and "which peer is the Jaime application's Juju leader"
  (Decision 2's leader, used for a different purpose: the single LLM call) —
  which do not have to be, and in general are not, the same unit.

## Decision 6: publish a bounded, unit-specific structured payload

Each unit publishes a versioned JSON payload to its own unit databag. It is a
projection of the incident evidence, not the report, and it carries **only
unit-specific** data.

Scope split — application-level evidence is excluded, because it is identical
for every peer watching the same monitored application and the leader already
has it from its own collection:

| Report section | Scope | Published? |
| --- | --- | --- |
| header charm details (name/channel/revision/origin/base/version) | application | no |
| `## Charm config`, `## Available actions`, `## Charm links` | application | no |
| unit, status, status-message, first-seen, status-since, incident id | unit | yes |
| `## Recent unit logs` and the summary's error lines | unit | yes |
| `## Log files`, `## Processes`, `## Systemd units` / `## Failed systemd units` | unit | yes |
| `## Network ports`, `## Network connections`, `## Firewall rules` | unit | yes |
| `## Environment variables`, `## Health commands` | unit | yes |
| `## Snap services` / `## Failed snap changes` / `## Snap logs`, `## Snap packages` | unit | yes |
| `## Journal`, `## Disk usage`, `## Memory` | unit | yes |

The executive summary is mixed: its error lines are unit-specific (published),
its "config changed from default" lines are application-level (the leader
supplies them).

Known limitation (accepted): the published `open_incidents` map and the
`evidence:<app>` values are keyed by **application**, so a single Jaime unit
carries one incident and one evidence blob per monitored application. When a
machine hosts two units of the *same* application and a Jaime unit watches both
co-locatedly, the second overwrites the first in the published payload, so the
leader correlates only one of them. This needs the unusual shape of a doubled-up
application on one machine; fixing it re-keys the peer payload by monitored unit
(a schema change) and is deferred rather than solved here. The limitation is
documented so the payload is not read as promising per-unit correlation.

Tiering, adapted from `ARCHITECTURE.md`'s per-source treatment:

- **Tier 1 — always, individually capped:** identity and incident state;
  de-duplicated error/warning log lines; failure indicators (failed systemd
  units, failed snap services/logs).
- **Tier 2 — included while the budget allows:** processes, network ports, plan
  log files, environment variable names (set/unset only), snap services and
  inventory, health-command output. A section that does not fit is named in an
  omission marker.
- **Tier 3 — digest only:** disk, memory, `ss` connections, firewall rules
  (line count plus a small preview).

Dedup: within a peer the collection-time error/warning filter and
de-duplication are re-applied, with repeated log lines collapsed to a `×N`
timeline; across peers the leader collapses identical status messages
("N/M units blocked: <message>") and identical error lines.

Capping: a per-section cap plus a total payload budget, with deterministic
degradation — drop Tier 3, then Tier 2 (naming each), then cap Tier 1. It never
fails; every cut is marked. A per-section cap is itself a cut: when a helper
drops items to fit its own cap (say 100 error lines to the 40-line cap) it
records an omission marker and sets `truncated`, even though the payload still
fits the total budget. Otherwise a section silently loses lines with
`truncated=false` and no marker, which is not what "every cut is marked" means.
Redaction runs on each section's complete text
**before** it is filtered or capped, not only on the final bounded payload: a cap
or line truncation applied first can sever a multiline secret's BEGIN/END marker,
leaving the remainder unrecognisable. The bounded payload is redacted again
before serialization, so no secret reaches the databag. Because Tier 2 exists to
carry the evidence, a plan log file publishes a bounded, redacted excerpt of its
contents alongside its path and availability — path and status alone would drop a
fault that only the file records.

Lifecycle: state is published every cycle; the evidence digest is published
only while the unit has an open incident, and only when it changed (hash-gated),
so a large databag is not rewritten every cycle. `last_published` drives the
stale-peer rule (Decision 3).

Budget: a small constant per peer (order 8–16 KB; the implementation uses 12 KB
per published evidence blob), multiplied by the number of peers sharing the
relation. The ≥128 KB the spike wrote was the OS per-argument limit on
`relation-set`, not a Juju databag limit, so it does not bind. Juju's quota
table gives a key-length limit (256) and a ~64 KiB per-value limit; the `ops`
maintainers note those are declared for charm state, and that for relations the
only hard limit is Mongo's ~16 MB document size — and MB-scale databags break
`juju status` and the all-watcher regardless. Each `evidence:<app>` is its own
databag value, so the per-value limit is what matters and 12 KB sits far below
it. The per-relation *total* is measured in implementation with 3+ peers.

Rejected:

- **Publish the 6.1 projection.** It is a Markdown view of a rendered report
  aimed at a prompt, is not unit-scoped, and would make a not-yet-merged change
  a prerequisite; this spec owns its bounding instead.
- **Publish the whole report.** Too large, multiplied by peer count, and it
  would send application-level evidence N times.

## Decision 7: the leader does not fetch peer reports

A unit cannot read another unit's report file: there is no cross-unit
filesystem access, no hook-to-hook action RPC, and no controller-API file
route. The peer relation databag is the only channel, so the bounded payload of
Decision 6 is the leader's entire view of a peer's evidence. Full per-unit
reports stay on each unit's disk and remain individually retrievable by the
operator; the cluster report references the per-unit incident ids.

Rejected:

- **An authenticated in-charm HTTP endpoint.** It would let the leader fetch
  full reports, but it needs a long-running daemon and an open port on every
  unit (a charm serves HTTP from no process otherwise), plus auth and TLS. It
  contradicts `ARCHITECTURE.md`'s existing rejection of an in-charm HTTP
  listener, breaks `AGENTS.md`'s "avoid background daemons, services, ports"
  rule, adds a new network surface whose auth key is readable by every model
  user, and reintroduces the synchronous request/response Decision 2 rejects.
  Concatenating full reports would also re-inflate the prompt this phase exists
  to bound. Tracked as a possible separate future spec with its own security
  review, not folded in here.

## Decision 8: only the leader makes automatic calls in a multi-unit application

A monitored application with more than one Jaime peer watching it — a multi-unit
workload — has **exactly one automatic provider call per episode**, made by the
Juju application leader of the Jaime subordinate, and only while that leader is
itself watching the monitored application (the application scope of Decision 1).

The one call covers either mode of Decision 9:

- `single` — exactly one member (the leader or a follower) is unhealthy; the call
  is for that member's incident.
- `cluster` — two or more members are unhealthy together; the call is for the
  cluster incident.

Followers never make an automatic call for the application. A single-unit
monitored application is unchanged: its one Jaime unit makes its own automatic
call exactly as it does today.

The leader builds the call's context from what it already has: its own collected
evidence plus the peers' bounded published payloads (Decision 6) plus the
leader's application-level evidence. It never reads a peer's report file
(Decision 7). When the leader is itself the unhealthy unit it uses its own
collected context, as today.

Consequence of the leader-scope gap (see "Open implementation check"): if the
Juju leader is not watching the application, no automatic call is made for it
that cycle. Followers still do not call, so the application waits for the leader
to watch it rather than falling back to N per-unit calls.

While a peer on the relation has not published its `state` yet, its membership is
**unknown**, so a unit does not make a per-unit automatic call: the peer's later
publication could make the application multi-unit and give it an aggregate call
for the same episode, a second call. Once a peer has published, only its actual
`monitored_apps` count, so a peer watching a different application does not keep
deferring this one. A peer that never publishes therefore keeps the per-unit call
deferred (an accepted consequence, like the leader-scope gap above).

The deferral is **consumed** when the aggregate call happens. A unit that opened
its incident before membership was known records `pending_auto_suggest` (see
Decision 9); when the leader's aggregate entry makes the application's one
automatic call, the leader clears that flag on its own deferred incident(s) for
that application at the point the call is claimed — before the provider runs, so
a failure consumes it too, since `call_state` becomes `done` either way. Without
this the flag would survive the aggregate call and, if the application later
resolved to single-unit while the incident stayed open, resume as a second
per-unit call for an episode the aggregate already answered.

Rejected:

- **Keep per-unit automatic calls and add a cluster call.** Produces N+1 calls
  for one cluster-wide fault — the duplicated cost this phase exists to remove.
- **Let a follower own its own lone-fault call.** Reintroduces the
  second/inconsistent answer Decision 4 rejects, and leaves the one-call rule
  undefined for the cycle in which the fault becomes a cluster.

## Decision 9: the leader keeps one application-keyed aggregate entry in the application databag

The leader maintains **one entry per monitored application** in the peer
**application** databag (`relation.data[self.app]`), keyed by the application
name. The entry holds:

| Field | Meaning |
| --- | --- |
| `mode` | `single` when exactly one member is unhealthy, `cluster` once two or more are |
| `members` | `{jaime_unit: per_unit_incident_id}`, the member incidents being correlated |
| `incident_id` | the leader-owned aggregate incident id (a fresh UUID) |
| `opened_at` / `closed_at` | when the entry opened and, once done, closed |
| `leader` | the owning unit's name, published so followers can name it |
| `suggestion` | the generated suggestion, redacted and bounded, or absent |
| `usage` | the token/cost record of the one call, or absent |
| `call_state` | `pending` / `in_progress` / `done`: the automatic call's claim state |
| `call_claimed_at` | when an `in_progress` claim was written, kept for visibility; not used to time out a retry |
| `ai_error` | the reason the last automatic call failed, or absent; surfaced in the leader's status and cleared on success |
| `suggestion_hash` | the `members_hash` the current one-shot suggestion was based on; a mismatch makes it stale |
| `members_hash` | hash of the report's inputs (members, evidence hashes, staleness) |

The per-unit payloads of Decision 6 stay in each **unit** databag; this entry is
separate and application-scoped, so it is not multiplied by the peer count.

Lifecycle: the entry opens when at least one member is unhealthy, transitions
from `single` to `cluster` when a second member goes unhealthy, and closes when
no member still has an open incident for the application — a temporary drop in
the watcher set (a peer leaving the relation) does not close it, so it is not
reopened and re-called. A recorded member **absent** from the peers' published
state is treated as still open, not as recovered: leaving the peer relation is
not proof of recovery, and closing on it would let a returning peer open a fresh
episode and call again for a fault that never went away. The consequence is that
a permanently removed member keeps the entry open until an explicit `reset`,
which is the documented recovery. Because it lives in the application databag it
survives a leader re-election (requirement: a cluster incident survives a leader
change), and every peer can read it — the trust boundary is the Jaime
application's own units.

The single automatic call is **claimed before the provider is invoked**: the
leader sets `call_state=in_progress` with `call_claimed_at` and writes it to the
databag, then calls, then records `done`. The claim is **not auto-retried**: an
`in_progress` claim stays `in_progress` across leadership changes and crashes,
whatever `call_claimed_at` says, because the provider call may have already
completed — the only thing a crash or a lost leadership proves is that the
`done` save did not land, not that the call did not happen. Auto-retrying would
risk a second provider call (and a second, possibly different, suggestion) for
an episode that was already answered. A stuck `in_progress` claim is instead
surfaced (`call_state` is part of the `show-status` and `list-incidents` rows)
and cleared only by an explicit `reset`, which closes the entry; the next cycle
then opens a fresh episode with its own call if the application is still
unhealthy. Report creation failing is distinct from a claimed call: while the
report is missing the claim stays `pending` and the call is made once the report
is written.

Durability limit (accepted). Juju stages relation-databag writes and commits
them only when the hook returns successfully, so the `in_progress` claim is not
durable *while* the hook that writes it is still running. The claim, the
provider call and the `done` save all happen in one monitoring hook, so a crash
or restart between the call and the hook's completion discards the staged claim:
the databag still reads `pending` and a re-elected leader can make one duplicate
call for the episode. This is a narrow window, and exactly-once across such a
crash is not achievable with staged databag writes alone — the databag cannot
record "about to call" durably before the call and "called" durably after it in
a way that tells a crash mid-call apart from a call not yet started. The design
therefore documents the limit rather than pretending the claim is durable;
`reset` clears a resulting duplicate or stuck episode.

Provider failures are surfaced. An automatic call that fails stores the reason
in the entry (`ai_error`) and does not block, because the aggregate call runs
with the non-blocking error mode. The leader reconciles that reason into its own
unit status on every monitoring cycle (a `BlockedStatus`, unless a controller
error or a same-machine stand-down already applies), exposes it in the
`show-status` and `list-incidents` rows, and clears it once a later call or an
explicit `ask`/`get-suggestion` succeeds.

Report staleness gates the cached answer. The report is rewritten whenever
`members_hash` changes — members, evidence or staleness — without a second
call, and `members_hash` itself only advances once the rewrite it describes has
actually been saved, so a failed rewrite is retried rather than silently
accepted as caught up. Because the cluster report file name is stable
(`<incident-id>.md`), the leader records, in `suggestion_hash`, the
`members_hash` a one-shot suggestion was based on, and treats a cached
suggestion as stale — regenerating it on the next explicit action — whenever it
differs from the entry's current `members_hash`. The automatic call state is
left untouched, so only an explicit action regenerates.

The shared entry is **bounded by bytes**. The entry holds the aggregate
incident's conversation — up to `MAX_TURNS` turns, each an LLM description and
its commands — serialized into one application-databag value, alongside every
other monitored application's entry. Unlike `evidence:<app>` (Decision 6) it had
no size bound, so a few long provider responses or follow-up questions could
exceed Juju's per-value limit, fail the relation write and lose the leader's
aggregate state. Each entry is now trimmed to a byte budget before it is written,
dropping the oldest turns first and truncating an over-long turn as a last
resort; the newest turns — the ones `ask`, `list-suggestions` and the cache read
— are kept. This trades shared conversation depth for a write that cannot fail on
size; the per-unit and cluster reports on disk are regenerated from the evidence
and are unaffected.

Rejected:

- **Keep the aggregate entry on the leader's local disk.** Lost on re-election,
  which would reopen or duplicate the cluster incident the requirement says must
  continue.
- **Reuse `StatusTracker` under a synthetic key** (e.g. `cluster/<app>`).
  `StatusTracker`, `show-status` and `show-usage` filter on
  `unit_name.split("/")[0]`; a non-unit key would leak into those filters and
  blur the per-unit state this phase deliberately leaves unchanged.

## Decision 10: the aggregate entry is visible only on the leader

`show-status`, `list-incidents` and `show-usage` surface the aggregate entry
**only on the unit that owns it** — the leader. A follower running them reports
its own per-unit state alone and does not render the aggregate entry.

A follower still reads the application databag, but only to answer one question:
*is this incident leader-owned, and who is the leader?* — which it needs to
reject a write action (Decision 11). It does not expose aggregate content.

`get-suggestion` accepts an optional `incident-id` (as `ask` and
`list-suggestions` already do) to name one aggregate when more than one is open.
Without an id, more than one open aggregate is reported as **ambiguous** rather
than silently falling through to per-unit handling, which could make an extra
call. `ask` and `get-suggestion` serve their single open aggregate; the
`list-suggestions` no-id case likewise rejects more than one open aggregate,
but otherwise lists the per-unit conversations plus a single open aggregate's
turns, as before.

`reset` on the leader also closes every open aggregate entry (reason `manual
reset`) and republishes its own unit state, so a reset does not leave the shared
entry open in `show-status` or as the target of `get-suggestion` — including a
stuck `in_progress` claim, which `reset` is the way to clear. `list-incidents`
drops the local `cluster` audit rows and merges the leader's shared entries, so
the aggregate view follows the current leader rather than whichever unit happened
to write the rows; a follower drops every `cluster` row unconditionally. The one
exception is historical: because the leader keeps only one live entry per
application, a closed episode that a later episode has since overwritten would
otherwise disappear even though its audit rows remain on disk. The leader keeps
a `cluster` row from the audit log whenever its incident id is not the one
`_aggregate_incident_records` already reports fresh, so a past episode stays
visible once it is no longer the live one.

Known limitation (accepted): `show-usage` reads cluster usage from the live
aggregate entries, so it undercounts cluster cost once an entry is overwritten
by a later episode or its oldest turns are pruned or trimmed to the byte budget
(Decision 9). Per-unit usage is unaffected — it is persisted in the unit's own
usage log. The cluster call's usage is still written to the audit log
(`suggestion-generated` with `cluster`), but `show-usage` does not read it back.
Reconstructing cluster usage from the audit log, or a leader-local cluster usage
log, is tracked in `TASKS.md` 6.5.

Rejected:

- **Every unit renders the aggregate entry.** Duplicates the leader's view
  across N units and widens the surface that can drift from the single owner,
  for no operator benefit over "run it on the leader".

## Decision 11: the follower rejection is actionable and runs before any cache

`ask`, `get-suggestion` and `list-suggestions`, run on a follower for a
leader-owned incident, fail with a message that names the leader and prints the
command to re-run there:

```
cannot <verb> for incident <short-id> (application '<app>'): it is handled by
the application leader <leader-unit>.
Re-run on the leader: juju run <leader-unit> <action> [params]
```

| `action` | `<verb>` | `[params]` |
| --- | --- | --- |
| `get-suggestion` | `get a suggestion` | `incident-id=<aggregate-id>` |
| `ask` | `answer` | `incident-id=<aggregate-id> question="..."` (the operator's question, if any) |
| `list-suggestions` | `list suggestions` | `incident-id=<aggregate-id>` |

The printed `incident-id` is the leader's **aggregate** incident id, full, taken
from the shared member map (`members: {jaime_unit: per_unit_incident_id}`), not
the follower's per-unit incident id: the leader resolves incidents by aggregate
id and cannot look up a follower's own id. When no aggregate id has been
published yet the id is omitted and the leader resolves its single open
aggregate. The prose still names the incident's short id.

Whether an incident is leader-owned (and must redirect) also accounts for an
open aggregate entry, not only the current watcher count: a peer leaving the
relation can temporarily make an application look single-unit again while its
aggregate is still open (Decision 9), and a follower must still redirect for it
rather than serving its own per-unit incident locally.

`get-suggestion`'s explicit `incident-id`, when it names neither an open
aggregate nor a matching per-unit incident, fails rather than falling back to
whichever per-unit incident happens to be open — a typo or a stale id must not
silently generate a suggestion for an unrelated incident.

The ownership check runs **before** the suggestion-cache lookup, so a follower
never returns a cached suggestion.

If the leader has not published its unit name yet — the first cycle, or a leader
that has not run — the action still fails, with a fallback that does not invent a
unit:

```
cannot <verb> for incident <short-id> (application '<app>'): it is handled by
the application leader, which has not published yet.
Retry shortly, or run this action on the Jaime leader unit.
```

The message carries only the incident short id, the application name and the
leader unit — no report content and no secrets.

Rejected:

- **A terse "run this on the leader" with no unit or command.** Leaves the
  operator to find the leader themselves, which is the dead end Decision 4
  exists to close.

## Worked example: one unhealthy unit in a three-unit application

`postgresql` is a three-unit application; `jaime/1` is the Juju leader of the
`jaime` subordinate. Only `postgresql/0` is unhealthy, so the entry is `single`,
not `cluster` (Decision 9).

| # | Command | Result |
| --- | --- | --- |
| 1 | `juju run jaime/0 get-suggestion` | Fails (Decision 11): names `jaime/1` and prints the command to re-run there. No LLM call. |
| 2 | `juju run jaime/1 get-suggestion` | Succeeds: the leader returns or generates the one suggestion for the `single` entry, from its own evidence plus the peers' payloads. |
| 3 | `juju run jaime/0 ask question="..."` | Fails (Decision 11), names `jaime/1`. No LLM call. |
| 4 | `juju run jaime/1 ask question="..."` | Succeeds: one call, appended as a turn on the aggregate entry. |
| 5 | `juju run jaime/0 show-status` | Shows only `jaime/0`'s own per-unit record (`postgresql/0 = error`). The aggregate entry is not shown (Decision 10). |
| 6 | `juju run jaime/1 show-status` | Shows the `single` aggregate entry for `postgresql` plus the leader's own monitored units. |

`jaime/0` still writes its own per-unit report for `postgresql/0`; the leader's
entry references it. If the Juju leader were `jaime/0`, ownership would follow
`is_leader()` and the two units' roles in rows 1–6 would swap.

## Bounds and safety

- Published peer context is the bounded, unit-specific payload of Decision 6,
  not the full report; this spec adds no new unbounded data to a relation
  databag. The full per-unit report stays on each unit's disk.
- Stale-peer labelling is informational only — it never blocks the leader
  from producing a report and a suggestion with the data it has.
- No new network exposure: everything here uses the existing peer relation
  (Juju-managed transport), consistent with the rejected-alternatives list in
  `ARCHITECTURE.md`'s "Conversational suggestions" section, which already
  turned down an in-charm HTTP listener for a related reason.
- Leader-owned usage accounting means a follower never calls a provider for a
  leader-owned incident (Decision 8), so there is no path to double-billing one
  application's incident across peers, whether it is `single` or `cluster`.
- The aggregate entry of Decision 9 is application-scoped, so it is stored once
  per application rather than once per peer; its suggestion is redacted and
  bounded before it is written, and the follower rejection message of Decision 11
  carries no report content or secret.
- The call claim removes the duplicate-call risk of a normal crash or a
  leadership loss during the provider call: the claim is not auto-retried, so an
  interrupted attempt stalls that episode (visible as a stuck `in_progress`
  claim) rather than risking a second call for one that may have already
  succeeded. The operator clears it with `reset`, which closes the entry and
  lets a still-unhealthy application open a fresh episode next cycle.
- The claim's durability limit is accepted, not hidden: Juju commits a
  relation-databag write only when the writing hook returns, so a crash between
  the provider call and the hook's completion can lose the staged claim and
  allow one duplicate automatic call after a re-election (Decision 9). The
  operator's recovery is `reset`.

## Edge cases

| Case | Behaviour |
|---|---|
| Juju-elected application leader is not watching the relevant application this cycle | No leader acts and no automatic call is made for that application this cycle; documented as a known gap, not solved here — see "Open implementation check" |
| A peer never publishes (down, cordoned, crashed hook) | Marked stale using its own `failure-timeout-minutes` × 2; aggregation proceeds without it |
| Leader changes mid-incident | New leader reads the same aggregate entry (mode, members, suggestion, usage) from the peer application databag and continues it; no reopen, no duplicate |
| Leader unit is destroyed mid-incident | Juju re-elects; the new leader continues the same entry. The dead leader's local cluster report file is gone but is regenerable from the entry and the peers' payloads |
| Two co-located Jaime units, same watched unit | Lexically lower unit name acts; the other's status says so |
| `ask`/`get-suggestion`/`list-suggestions` on a follower for a leader-owned (single or cluster) incident | Action fails, names the current leader unit with the command to re-run there; no LLM call |
| A follower runs one of those actions before the leader has published | Fails with the fallback message of Decision 11; no LLM call |
| Any of those actions on a follower for a *single-unit* application's incident | Unaffected — behaves exactly as it does today |
| `show-status`/`list-incidents`/`show-usage` on a follower | Reports the follower's own per-unit state only; the aggregate entry is not shown (Decision 10) |
| All peers of an application are followers (leader not watching it) | Same as the first row: no aggregation and no automatic call this cycle for that application |

## Open implementation check

Juju's `is_leader()` is scoped to the whole application, not to which
principal a given unit happens to be watching. Decision 3's leader is
"restricted to peers watching the same monitored application," which can be
empty of the Juju-elected leader (first edge case above). This spec does not
add a secondary, per-application election to cover that gap — it accepts the
gap and documents it, consistent with "Simplicity First" in `AGENTS.md`. If
this proves too lossy in practice (the Juju leader frequently isn't watching
the relevant application), a secondary per-application election is the
follow-up, not a reason to block this spec.

## Non-goals

- Cross-model or cross-application federation (jaime-microceph talking to
  jaime-k8s talking to jaime-loki). See the proposal's "Not changing" section
  and `ARCHITECTURE.md`'s "Fleet and controller intelligence" idea.
- Any change to `mode: act` or command execution.
- A UI or external aggregator for cluster incidents — `show-status`,
  `list-incidents`, `ask` and `list-suggestions` are extended to understand a
  cluster incident, not replaced.
