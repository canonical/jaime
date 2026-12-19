# Tasks: Clustered operation for machine charms

## 1. Agree the design
- [x] [project] Review and agree `proposal.md`, `design.md` and
      `requirements.md` — Decisions 3, 4 and 5, plus Decisions 6 and 7 added
      after the spike
- [x] [project] Confirm whether `TASKS.md` 6.1 must land first. Decided: it
      must not — Phase 7 is self-contained and owns its bounded publication
      payload (Decision 6). Adopting 6.1 later is optional.
- [x] [test] Verify the subordinate peer relation on a real controller (spike):
      peers visible, peer unit databags readable, shared application databag,
      leader election, and a ≥128 KB databag write. Evidence is recorded in
      `design.md`.
- [x] [project] Amend the design while planning implementation: Decisions 8–11
      (leader-owned automatic calls in multi-unit applications, application-keyed
      aggregate entry in the application databag, leader-only read visibility,
      actionable follower rejection) and the worked-example table.

## 2. Implement: peer relation and publication
- [x] [charm] Add a `peers: cluster` relation to `charms/machine/charmcraft.yaml`
- [x] [python] New `jaime/cluster.py`: build the bounded, unit-specific
      publication payload (tiering, dedup, capping, redaction) as a versioned
      JSON structure
- [x] [python] Exclude application-level evidence (charm config, available
      actions, charm links, charm metadata) from the payload
- [x] [charm] Each unit publishes its payload and current incident state to its
      unit databag every monitoring cycle; publish the evidence digest only
      while an incident is open and only when it changed (hash-gated)
- [x] [python] Bound the payload to the fixed budget; truncate deterministically
      and log rather than fail
- [x] [test] Validate the per-relation *total* databag ceiling with 3+ peers
- [x] [charm] Same-machine dedup (Decision 5): detect two Jaime units sharing a
      machine and watching the same co-located unit; the lexically lower unit
      name acts, the other stands down and reports this in its unit status,
      replacing 4.3's detect-and-report-only behaviour

## 3. Implement: leader election and aggregation window
- [x] [charm] Elect a leader via Juju's `is_leader()`, restricted to peers
      currently watching the same monitored application as the incident being
      aggregated (Decision 2's foundation; see the "Open implementation check"
      in `design.md` for the known gap when the Juju leader isn't watching it)
- [x] [python] Aggregate from the peer relation databag's current state at
      trigger time; no explicit wait (Decision 3)
- [x] [python] Mark a peer stale when its last publication is older than 2× its
      own `failure-timeout-minutes`; never block on it
- [x] [python] Make the leader the sole owner of the automatic provider call in
      a multi-unit application: one call per episode, `single` for a lone fault
      and `cluster` at ≥2 unhealthy members; followers make none (Decision 8). A
      single-unit application keeps its own per-unit call.

## 4. Implement: aggregate and cluster incident lifecycle
- [x] [python] An application-keyed aggregate entry, distinct from the existing
      per-unit incident: `mode` (`single`|`cluster`), `members`, `incident_id`,
      `opened_at`/`closed_at`; correlates the per-unit incidents opened by each
      peer (Decision 9)
- [x] [charm] Store the aggregate entry — including the leader unit name, the
      suggestion and its usage — in the peer application databag, not a single
      unit's local state, so it survives leader re-election (Decision 9)

## 5. Implement: leader-owned LLM call, actions and usage accounting
- [x] [python] One LLM call per leader-owned incident, made only by the leader;
      the per-unit automatic call in a multi-unit application is suppressed
      (Decision 8)
- [x] [charm] `ask`, `get-suggestion` and `list-suggestions` reject on a
      follower for a leader-owned (single or cluster) incident, before any
      cache, with the actionable message of Decision 11; unaffected for a
      single-unit application
- [x] [python] Leader-owned `usage_log` entry per leader-owned LLM call; a
      follower never writes its own entry
- [x] [charm] `show-status`, `list-incidents` and `show-usage` surface the
      aggregate entry on the leader only (Decision 10)

## 6. Test
- [x] [test] Two peers, same application, same fault: exactly one cluster
      incident, one report, one LLM call
- [x] [test] A peer that never reports does not block the leader; its
      contribution is marked stale with a timestamp
- [x] [test] Leader changes mid-incident: the cluster incident continues
      without reopening or duplicating
- [x] [test] Two peers, same machine, same watched unit: exactly one acts
      (lexically lower name), the other's status says it stood down
- [x] [test] `ask`/`get-suggestion`/`list-suggestions` on a follower for a
      leader-owned (single or cluster) incident fail and name the leader;
      unaffected for a single-unit application
- [x] [test] A lone fault in a three-unit application: the entry is `single`,
      the leader makes the one call, followers make none, no cluster report
- [x] [test] The six worked-example commands (rows 1–6 in `design.md`) produce
      the documented results
- [x] [test] A follower rejection names the leader and prints the command; the
      fallback is used before the leader has published
- [x] [test] `show-status`/`show-usage` on a follower omit the aggregate entry;
      on the leader they contain it
- [x] [test] A single-unit application is unaffected (its one unit keeps its
      own automatic call)
- [x] [test] No double-counted usage across a leader change or across peers
- [x] [test] The published payload is bounded, unit-specific and secret-free;
      an over-budget payload truncates deterministically with markers
- [x] [test] The leader aggregates only from the databag (never a peer's report
      file or a network endpoint)

## 7. Document and close
- [x] [docs] Document clustered mode in `docs/reference/` once behaviour lands
- [x] [project] Remove the "detect and report" dedup language from
      `ARCHITECTURE.md`'s "Multiple Jaime units on one machine" once this spec
      ships, and record the design (aggregation key, leader scope, leader-owned
      automatic call, aggregate entry, dedup rule, follower-action behaviour,
      read visibility) in `ARCHITECTURE.md`'s Phase 7 section
- [x] [project] On merge: set `Status: done` in `proposal.md` and update the
      descriptive sections of `ARCHITECTURE.md`, `TASKS.md` 7 and
      `CHANGELOG.md`
