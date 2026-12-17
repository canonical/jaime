## Requirements

### Requirement: A multi-unit fault produces one cluster incident

When several peer units watching the same monitored application open a
watched-status incident within the same aggregation cycle, the leader SHALL
correlate them into one cluster incident rather than leaving them independent.

#### Scenario: two peers fault together
- **WHEN** two peer units of the same monitored application both have an open,
  watched-status incident
- **THEN** exactly one cluster incident exists for that application
- **AND** exactly one LLM call is made for it, owned by the leader
- **AND** exactly one report reflects both units' context
- **AND** no member unit makes an automatic call of its own

### Requirement: A stale peer does not block aggregation

The leader SHALL aggregate using the most recent data available for each peer
and SHALL NOT wait for a peer that has not published recently.

#### Scenario: a peer stops publishing
- **WHEN** a peer has not published to the relation in more than 2× its own
  `failure-timeout-minutes`
- **THEN** the leader still aggregates and produces a report
- **AND** that peer's contribution is marked stale, with its last-known
  timestamp, rather than silently omitted

### Requirement: A cluster incident survives a leader change

#### Scenario: leader changes mid-incident
- **WHEN** Juju elects a new application leader while a cluster incident is
  open
- **THEN** the new leader continues the same aggregate entry, read from the
  peer application databag
- **AND** no new incident is opened and no existing one is duplicated

### Requirement: Two co-located Jaime units never double-report one unit

#### Scenario: same machine, same watched unit
- **WHEN** two Jaime units share a machine and both resolve the same
  co-located unit as monitored
- **THEN** only the unit with the lexicographically lower name opens and
  reports the incident for that unit
- **AND** the other unit's status says it is standing down for that unit,
  rather than silently doing nothing

### Requirement: Only the leader answers for a leader-owned incident

The Jaime leader owns the aggregate entry and its single call; a follower
running `ask`, `get-suggestion` or `list-suggestions` for a leader-owned (single
or cluster) incident SHALL fail without calling a provider, and SHALL name the
current leader.

#### Scenario: get-suggestion on a follower
- **WHEN** `get-suggestion` runs on a follower for a leader-owned incident
- **THEN** the action fails
- **AND** the failure message names the current leader unit and prints the
  command to re-run the action there
- **AND** no LLM call is made by the follower

#### Scenario: ask on a follower
- **WHEN** `ask` runs on a follower for a leader-owned incident
- **THEN** the action fails, names the leader, and prints the command to re-run
  there
- **AND** no LLM call is made by the follower

#### Scenario: list-suggestions on a follower
- **WHEN** `list-suggestions` runs on a follower for a leader-owned incident
- **THEN** the action fails and names the leader
- **AND** the leader's suggestion is not read

#### Scenario: the same actions on the leader
- **WHEN** `get-suggestion`, `ask` or `list-suggestions` runs on the leader for
  the same incident
- **THEN** it succeeds, using the leader-owned aggregate entry

#### Scenario: a follower runs an action before the leader has published
- **WHEN** the leader unit has not published its name yet
- **THEN** the action fails with a fallback message
- **AND** no unit name is invented
- **AND** no LLM call is made

#### Scenario: a follower runs an action for a single-unit application
- **WHEN** the same actions are run on a unit for an incident that is not
  leader-owned (a single-unit application)
- **THEN** behaviour is unchanged from today

### Requirement: The follower rejection is actionable

#### Scenario: rejection message content
- **WHEN** an action is rejected on a follower for a leader-owned incident
- **THEN** the message names the leader unit and prints the command to re-run
  there
- **AND** the message contains no report content and no secret

### Requirement: A lone fault in a multi-unit application is leader-owned

When exactly one member of a multi-unit monitored application is unhealthy, the
leader SHALL own the single automatic call for it without forming a cluster.

#### Scenario: one of three units is unhealthy
- **WHEN** exactly one member of a three-unit application has an open incident
- **THEN** the aggregate entry is `single`, not `cluster`
- **AND** the leader makes exactly one automatic call for it
- **AND** followers make none
- **AND** no cluster report is produced

### Requirement: The aggregate entry is visible only on the leader

`show-status`, `list-incidents` and `show-usage` SHALL surface the aggregate
entry only on the leader.

#### Scenario: show-status on a follower
- **WHEN** `show-status` runs on a follower for an application with a
  leader-owned entry
- **THEN** the result contains the follower's own per-unit records only
- **AND** it does not contain the aggregate entry

#### Scenario: show-status on the leader
- **WHEN** `show-status` runs on the leader for the same application
- **THEN** the result contains the aggregate entry

### Requirement: Usage accounting for a leader-owned incident is not double-counted

#### Scenario: leader makes the leader-owned incident's LLM call
- **WHEN** the leader calls the provider for a `single` or `cluster` incident
- **THEN** exactly one `usage_log` entry is recorded for that call
- **AND** `show-usage` for that incident id reflects one call, not one per peer

### Requirement: The published payload is bounded and unit-specific

Each unit SHALL publish only a bounded, unit-specific projection of its
evidence, never the full report and never application-level sections.

#### Scenario: application-level evidence is published once
- **WHEN** several peer units watch the same monitored application
- **THEN** the charm config, available actions and charm links appear once in
  the cluster report (supplied by the leader), not once per peer
- **AND** each peer publishes only unit-specific evidence

#### Scenario: the payload is bounded
- **WHEN** a peer's unit-specific evidence exceeds the payload budget
- **THEN** the payload is truncated deterministically (Tier 3, then Tier 2,
  then Tier 1)
- **AND** the truncation is marked and never blocks the unit
- **AND** no secret is present in the published payload

### Requirement: The leader never reads a peer's report file

The leader SHALL aggregate only from the peer relation databag.

#### Scenario: no report fetch
- **WHEN** the leader builds a cluster report
- **THEN** it uses the published payloads plus its own collected context
- **AND** it does not read any other unit's report file, nor open a network
  endpoint to a peer
