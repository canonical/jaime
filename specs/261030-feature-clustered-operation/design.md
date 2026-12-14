# Design: Clustered operation for machine charms

Decisions 3 to 7 are this spec's own design calls; Decisions 1 and 2 restate
what `ARCHITECTURE.md` Phase 7 already settled, so the rest of the design has a
stated foundation to build on. Decisions 6 and 7 were added after the
peer-relation spike (below) and settle the publication payload and the rejected
report-fetch alternative.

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
clustered incident, fail with a message naming the current leader unit. The
operator (or a chat bot, per 4.15) re-runs the action against that unit.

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
fails; every cut is marked. The payload is **redacted** before serialization
(same rule as the report), so no secret reaches the databag.

Lifecycle: state is published every cycle; the evidence digest is published
only while the unit has an open incident, and only when it changed (hash-gated),
so a large databag is not rewritten every cycle. `last_published` drives the
stale-peer rule (Decision 3).

Budget: a small constant per peer (order 8–16 KB) — ample against the ≥128 KB
observed, but multiplied by the number of peers sharing the relation. The
per-relation *total* ceiling was not probed by the spike and is validated in
implementation with 3+ peers.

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
  clustered incident (Decision 4), so there is no path to double-billing one
  cluster incident across peers.

## Edge cases

| Case | Behaviour |
|---|---|
| Juju-elected application leader is not watching the relevant application this cycle | No leader acts for that incident this cycle; documented as a known gap, not solved here — see "Open implementation check" |
| A peer never publishes (down, cordoned, crashed hook) | Marked stale using its own `failure-timeout-minutes` × 2; aggregation proceeds without it |
| Leader changes mid-incident | New leader reads the same cluster incident id from the peer application databag and continues it; no reopen, no duplicate |
| Two co-located Jaime units, same watched unit | Lexically lower unit name acts; the other's status says so |
| `ask` on a follower for a clustered incident | Action fails, names the current leader unit; no LLM call |
| `ask` on a follower for a *non*-clustered (single-unit) incident | Unaffected — behaves exactly as it does today |
| All peers of an application are followers (leader not watching it) | Same as the first row: no aggregation this cycle for that application |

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
