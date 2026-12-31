# Clustered operation (machine charm)

A machine subordinate `jaime` unit runs per principal unit, so a multi-unit
application (a three-unit `postgresql`, say) produces one Jaime unit per
principal unit. Without clustering, a cluster-wide fault would open one
incident, make one AI call and write one report per unit, with no view that
ties them together.

Clustered operation makes the units of one monitored application coordinate over
a `cluster` peer relation, so a multi-unit fault produces **one** leader-owned
incident and **one** AI call.

This applies to the machine subordinate charm only. The Kubernetes charm has no
peer relation and keeps per-unit behaviour.

## How it works

- Every unit publishes to its own side of the `cluster` peer relation on each
  monitoring cycle:
  - `state`: its identity, the applications it monitors, and its per-unit
    incident state;
  - `evidence:<app>`: a bounded, unit-specific projection of its incident
    context, written only while that incident is open and only when it changed.
    Application-level evidence (charm config, actions, links, metadata, live
    config) is never published — the leader supplies it once.
- The **Juju application leader**, while it is also watching the application,
  keeps one **aggregate entry per monitored application** in the peer
  *application* databag. The entry is `single` when exactly one unit is
  unhealthy and `cluster` once two or more are.
- The leader makes the **single automatic AI call** for that entry, from its own
  evidence plus the peers' published evidence, and records the suggestion and
  its usage in the entry. Followers never make an automatic call for an
  application watched by more than one unit.
- The call is **claimed** in the shared entry before the provider is invoked, so
  a crash or a leader change during the call does not duplicate it. The claim is
  **not auto-retried** — it may have already completed — so a stuck claim stays
  visible (in `show-status`/`list-incidents`) until an operator clears it with
  `reset`. The report is rebuilt whenever a member's evidence or staleness
  changes, without a second call, and only once the rebuild has actually been
  saved, so a failed rewrite is retried rather than accepted as caught up. A
  rebuilt report also makes a previously served suggestion stale: the next
  `get-suggestion` regenerates instead of returning the old answer.
- Because Juju only commits a `cluster` databag write when the writing hook
  finishes, a crash *between* the provider call and the end of that hook can lose
  the claim and let a re-elected leader make one duplicate call. This is a narrow
  window; exactly-once across such a crash is not achievable with relation
  databags alone, so it is documented rather than hidden. `reset` clears the
  duplicate or stuck episode.
- If the automatic call fails (an AI provider error), the reason is surfaced: the
  leader's own unit status becomes blocked and the reason appears in
  `show-status`/`list-incidents`, and is cleared once a later call — automatic or
  an explicit `ask`/`get-suggestion` — succeeds.
- A single-unit application is unchanged: its one unit makes its own automatic
  call as before.

The state and evidence live in the relation databag; the full per-unit report
stays on each unit's disk. The leader never reads another unit's report file.

## Actions

The aggregate entry is visible **only on the leader**. A follower running
`show-status`, `list-incidents` or `show-usage` reports its own per-unit state
and omits the aggregate entry.

For a leader-owned incident, `ask`, `get-suggestion` and `list-suggestions` run
on a follower **fail** and name the leader, rather than answering locally or
silently proxying:

```
cannot get a suggestion for incident 5f3a1c9d (application 'postgresql'): it is
handled by the application leader jaime/1.
Re-run on the leader: juju run jaime/1 get-suggestion
```

Run the action on the leader to get the answer, `ask` a follow-up or list the
conversation. The printed command targets the leader's **aggregate** incident id
when one is published, since the leader cannot resolve a follower's own per-unit
id; without one the id is omitted and the leader resolves its single open
aggregate. A single-unit application's incidents are unaffected — those actions
behave exactly as before. A peer leaving the relation can briefly make an
application look single-unit again while its aggregate is still open; a
follower still redirects rather than answering locally in that window.

When more than one aggregate incident is open, name one with `incident-id` —
`get-suggestion` now takes it too, alongside `ask` and `list-suggestions`. A
no-id request with several open aggregates fails as ambiguous rather than falling
through to a per-unit answer. An `incident-id` that names neither an open
aggregate nor a matching per-unit incident also fails, rather than silently
answering for an unrelated incident.

`reset` on the leader also closes its open aggregate entries — including a stuck
`in_progress` claim — so a reset does not leave the shared entry in `show-status`
or as the target of `get-suggestion`. `list-incidents` merges in the leader's
shared entries and drops the local per-unit records of the currently live
cluster incidents, so the aggregate view follows the current leader; a past
episode an application's later one has since overwritten still appears, read
back from the audit log.

## Limitations

- Clustering needs no controller credentials: it uses the `cluster` peer
  relation only, and each unit already publishes the applications it monitors
  (its principal) with `watch-applications` left empty. `watch-applications`
  and `juju-api-user`/`juju-api-password` are needed only for co-located
  monitoring (4.3) and the same-machine deduplication below.
- The acting leader must itself be watching the application. If the Juju
  application leader is watching a different application, no unit aggregates for
  that one this cycle. In the usual subordinate topology every unit of the
  application watches it, including the leader, so this is rare.
- Aggregation does not wait for a slow peer. A peer that has not published
  recently is marked **stale** in the report (with its last-known timestamp) and
  the leader proceeds with what it has.
- One AI call is made per aggregate entry. If a lone fault later becomes a
  cluster, the report is regenerated from the new evidence but no second AI call
  is made for the same episode.
- While a peer has not published its state yet, the application is treated as
  possibly multi-unit, so the automatic call is deferred rather than risking a
  second call once the peer's membership is known. It resumes once membership
  becomes known (the peer publishes, or the application resolves to single-unit);
  a peer that never publishes keeps it deferred. The deferral is consumed when
  the leader's aggregate entry makes that application's automatic call, so it
  cannot later resume as a second per-unit call for an episode already answered.
- A recorded member that leaves the peer relation is treated as **still open**,
  not recovered: leaving the relation does not prove the fault cleared, and
  closing on it would let the peer open a fresh episode and call again on return.
  A permanently removed member therefore keeps the aggregate open until an
  operator runs `reset`.
- The published state and evidence carry **one incident per (Jaime unit,
  application)**. If one machine hosts two units of the same application and a
  Jaime unit watches both co-locatedly, only one is correlated. This shape
  (a doubled-up application on one machine) is not supported; the peer payload
  is not a per-unit correlation for a single application.
- The shared aggregate conversation is bounded by size before it is written, so
  after a very long conversation `ask` and `list-suggestions` show only the most
  recent turns.
- `show-usage` on the leader undercounts cluster cost once an aggregate episode
  has been overwritten or its conversation trimmed: cluster usage is read from
  the live shared entry, unlike per-unit usage, which is persisted to the unit's
  usage log.

## Same-machine deduplication

When two Jaime units share a machine and both watch the same co-located unit
(the 4.3 "detect and report" case), the unit with the lexicographically lower
name acts and the other stands down, saying so in its unit status. This needs
`watch-applications` and the controller credentials that co-located monitoring
already requires.

The election only counts a peer that watches one of the **same** co-located
units, judged from the peer's published `monitored_apps`; a peer handling a
different application (or one that has not published) does not make this unit
stand down. Likewise, a unit that stands down closes only the incidents whose
application the acting peer is known to watch, so it neither leaves a unit
unmonitored nor keeps publishing a duplicate member of the leader's cluster
incident.
