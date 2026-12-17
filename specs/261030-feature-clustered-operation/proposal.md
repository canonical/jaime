# Proposal: Clustered operation for machine charms

Type: feature
Status: proposed

Tracks `TASKS.md` 7. Self-contained: it does **not** depend on `TASKS.md` 6.1
(the prompt budget and compaction projection). That projection is built from a
rendered report for a prompt; this phase needs a bounded, unit-specific payload
for a Juju relation databag, which it defines itself (Decision 6 in `design.md`).
Adopting 6.1 later is an optional follow-up, not a prerequisite.

## Why

A subordinate Jaime unit runs per principal unit today, so a multi-unit
application (a 3-unit `postgresql`, say) produces as many independent
incidents, LLM calls and reports as it has units, for what is often one
cluster-wide fault. There is no view that ties them together.

Two Jaime units can also already land on the same machine, when Jaime is
related to more than one principal on that host. With `watch-applications`
set, both then resolve the same co-located unit as monitored and open
duplicate incidents for the same fault. 4.3 detects this and reports it in the
unit's status, but does not fix it — `ARCHITECTURE.md`'s "Multiple Jaime units
on one machine" explicitly defers the fix to the peer relation this spec adds.

## What changes

- A peer relation on the machine subordinate charm (`charms/machine/charmcraft.yaml`).
- Every unit continuously publishes a bounded, **unit-specific** structured
  payload (not the raw report) and its current incident state to its peer
  relation databag, on every monitoring cycle. Application-level evidence
  (charm config, available actions, charm links, charm metadata) is *not*
  published — it is identical for every peer watching an application, and the
  leader already has it from its own collection.
- The peer relation databag is the **only** channel between units: no unit
  reads another unit's report file (there is no cross-unit filesystem, RPC or
  action route, and no HTTP endpoint is added). Full per-unit reports stay on
  each unit's disk and remain individually retrievable; the cluster report
  references them.
- A leader — the Juju application leader, and only while it is watching the same
  monitored application as the incident being aggregated, not the whole peer set
  — aggregates the published state into one leader-owned, application-keyed
  aggregate entry. The entry is `single` when exactly one member is unhealthy,
  and escalates to a `cluster` incident once two or more members are unhealthy
  together.
- In a **multi-unit** application the leader owns the single automatic LLM call
  per episode: once for a lone unhealthy unit's incident, once for the cluster
  at two or more. Followers never make an automatic call for the application. A
  single-unit application is unchanged.
- The leader's aggregate entry — its mode, member incident ids, the generated
  suggestion and its usage — is stored in the peer **application** databag, not
  on one unit's disk, so it survives a leader re-election.
- `ask`, `get-suggestion` and `list-suggestions`, run on a follower for a
  leader-owned (single or cluster) incident, fail with an actionable message
  naming the current leader unit and printing the command to re-run there,
  rather than answering locally or silently proxying. `show-status`,
  `list-incidents` and `show-usage` surface the aggregate entry **only on the
  leader**; a follower reports only its own per-unit state.
- Two Jaime units sharing a machine and watching the same co-located unit stop
  opening duplicate incidents: a deterministic rule picks exactly one to act,
  the other stands down and says so in its status.

## Not changing

- Per-unit detection, the per-unit incident and each unit's own report
  (`principal.py` / `StatusTracker`). This phase aggregates on top of it; a unit
  still tracks and reports its own incident independently of whether
  aggregation succeeds. What moves is *call ownership*: in a multi-unit
  application the automatic provider call is made once, by the leader
  (Decision 8 in `design.md`).
- A single-unit monitored application, which keeps today's behaviour end to end.
- Multi-application monitoring (4.3), already shipped and bounded to a unit's
  own host.
- Cross-model or cross-application aggregation — for example a machine Jaime
  and a Kubernetes Jaime correlating one incident together. Explicitly out of
  scope; tracked separately under the "Fleet and controller intelligence" idea
  in `ARCHITECTURE.md`. No HTTP endpoint is added to either charm by this spec.
- The Kubernetes charm, which has no peer relation and is unaffected.
- `mode: act`. Still blocked; aggregation changes nothing about what gets
  executed.

## Impact

- `charms/machine/charmcraft.yaml` — new `peers: cluster` relation
- `charms/machine/src/charm.py` — peer publication, leader election scoped to
  the watched application, the leader-owned aggregate entry and call, and
  same-machine dedup
- `jaime-package/jaime/cluster.py` (new) — the bounded, unit-specific
  publication payload (tiering, dedup, capping, redaction), the aggregate
  builder, and the application-keyed aggregate/cluster model
- `jaime-package/jaime/core.py` — call ownership: in a multi-unit application,
  suppress the per-unit automatic call and make the single leader-owned call
- `jaime-package/jaime/actions.py` — actionable follower rejection for
  leader-owned incidents, leader-only read views, leader-owned usage accounting
- `tests/unit/`, `charms/machine/tests/`
- `ARCHITECTURE.md` descriptive sections and `docs/reference/` — updated on
  close, not as part of this proposal
