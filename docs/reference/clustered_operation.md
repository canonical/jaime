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
behave exactly as before.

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
  second call once the peer's membership is known. A peer that never publishes
  keeps this application's automatic call deferred.

## Same-machine deduplication

When two Jaime units share a machine and both watch the same co-located unit
(the 4.3 "detect and report" case), the unit with the lexicographically lower
name acts and the other stands down, saying so in its unit status. This needs
`watch-applications` and the controller credentials that co-located monitoring
already requires.

A unit that stands down also closes any incident it had already opened for a
co-located unit it no longer acts for, so it is not published as a duplicate
member of the leader's cluster incident.
