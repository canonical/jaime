#!/usr/bin/env python3
"""Jaime charm — diagnostics plan generation on relation-joined."""

import datetime
import json
import logging
import os

from ops import JujuContext
from ops.charm import CharmBase
from ops.framework import StoredState
from ops.hookcmds import goal_state
from ops.main import main
from ops.model import ActiveStatus, BlockedStatus, MaintenanceStatus, ModelError

from jaime.aggregate import (
    CALL_STATE_DONE,
    CALL_STATE_IN_PROGRESS,
    bound_entry,
    build_members,
    call_is_due,
    entry_new,
    member_map,
    members_fingerprint,
    mode_for,
    render_cluster_report,
)
from jaime.cluster import (
    bound_evidence,
    build_evidence,
    build_state,
    deserialize,
    incident_state,
    serialize,
)
from jaime.collector import collect_charm_config, collect_context
from jaime.controller import (
    ControllerAuthError,
    ControllerError,
    extract_app_metadata,
    extract_unit_statuses,
)
from jaime.core import CREDENTIALS_REJECTED, CREDENTIALS_REQUIRED, CoreMixin
from jaime.diagnostics import (
    build_prompt,
    make_empty_plan,
    read_diagnostics_file,
    validate_diagnostics,
    write_diagnostics_file,
)
from jaime.incident import Incident, Turn
from jaime.names import app_of
from jaime.principal import StatusTracker
from jaime.report import report_path
from jaime.timeutil import utc_now, utc_now_iso

logger = logging.getLogger(__name__)


def co_located_actor(self_name: str, peer_names) -> str | None:
    """The unit that acts for co-located units, or None when there are no peers.

    Decision 5: when two Jaime units share a machine and both watch the same
    co-located unit, the lexicographically lower unit name acts and the other
    stands down. Each unit computes this independently from its own name and the
    co-located peer names, so no election round-trip is needed.
    """
    names = sorted(set(peer_names) | {self_name})
    if len(names) < 2:
        return None
    return names[0]


class JaimeCharm(CoreMixin, CharmBase):
    _diagnostics_dir = "/var/lib/jaime"
    _diagnostics_path = f"{_diagnostics_dir}/diagnostics.json"
    _context_dir = "/var/lib/jaime/incidents"
    _stored = StoredState()

    def __init__(self, *args):
        super().__init__(*args)
        self._status_tracker = StatusTracker()
        # Whether the plan on disk came from the diagnostics option, so that
        # clearing the option regenerates it instead of keeping a stale plan.
        self._stored.set_default(diagnostics_from_config=False)

        self.framework.observe(self.on.config_changed, self._on_config_changed)
        self.framework.observe(self.on.update_status, self._on_update_status)
        self.framework.observe(self.on.principal_relation_changed, self._on_principal_changed)
        self.framework.observe(self.on.principal_relation_joined, self._on_principal_joined)
        self.framework.observe(self.on.principal_relation_broken, self._on_principal_broken)

        self.framework.observe(self.on.collect_context_action, self._on_action_collect_context)
        self.framework.observe(self.on.generate_report_action, self._on_action_generate_report)
        self.framework.observe(self.on.get_suggestion_action, self._on_action_get_suggestion)
        self.framework.observe(self.on.ask_action, self._on_action_ask)
        self.framework.observe(self.on.list_suggestions_action, self._on_action_list_suggestions)
        self.framework.observe(self.on.show_status_action, self._on_action_show_status)
        self.framework.observe(self.on.show_usage_action, self._on_action_show_usage)
        self.framework.observe(self.on.list_incidents_action, self._on_action_list_incidents)
        self.framework.observe(self.on.reset_action, self._on_action_reset)

    # ------------------------------------------------------------------
    # Monitoring
    # ------------------------------------------------------------------

    def _substrate_config_error(self) -> str | None:
        """Apply the diagnostics option when it is set or was just cleared.

        A non-empty option is validated and written on every config-changed,
        so an invalid one keeps the unit blocked. Clearing it after an operator
        plan was applied regenerates the plan as on relation-joined; otherwise
        config-changed never calls the AI provider.
        """
        if self.model.config.get("diagnostics", ""):
            return self._ensure_diagnostics()
        if self._stored.diagnostics_from_config and self._get_principal_name():
            return self._ensure_diagnostics()
        return None

    def _on_update_status(self, event):
        with self._hook_cache():
            self._monitor()

    def _monitor(self):
        """Observe the principal and co-located units, then drive their incidents."""
        relations = self._principal_relations()

        if not relations:
            self.unit.status = MaintenanceStatus("waiting for principal relation")
            self._publish_cluster_state()
            return

        # The principal is always monitored, and always from the local
        # goal-state hook tool: it needs no credentials and keeps working
        # when the controller is unreachable.
        observations = self._principal_observations()

        # Co-located units are opt-in and read from the controller API.
        # Empty watch-applications means no controller connection at all. A
        # controller problem still lets the principal be processed, then wins
        # the unit status.
        error_status = None
        other_jaime: list[str] = []
        co_located_units: set[str] = set()
        if self._watch_applications():
            prereq = self._prerequisite_error()
            if prereq:
                error_status = BlockedStatus(prereq)
            else:
                try:
                    statuses, other_jaime = self._fetch_co_located_statuses()
                except ControllerError as e:
                    error_status = self._controller_error_status(e)
                else:
                    now_iso = utc_now_iso()
                    co_located_units = set(statuses)
                    observations += [
                        (unit_name, info["status"], info.get("since") or now_iso, info.get("message", ""))
                        for unit_name, info in statuses.items()
                    ]

        # Same-machine dedup (Decision 5): when another Jaime unit on this host is
        # watching the same co-located units and has the lexically lower name,
        # this unit stands down for them and says so in its status.
        lower_peer = self._same_machine_dedup(other_jaime, co_located_units)
        if lower_peer is not None:
            covered = self._peer_covered_units(lower_peer, co_located_units)
            observations = [obs for obs in observations if obs[0] not in covered]
            self._retire_stood_down(covered)

        self._process_units(observations)
        self._publish_cluster_state()
        self._aggregate()
        if error_status is not None:
            self.unit.status = error_status
            return
        if lower_peer is not None:
            self._report_stand_down(lower_peer)
            return
        # The automatic aggregate call runs with the non-blocking error mode, so
        # its failure would otherwise leave the leader Active with no visible
        # reason. Reconcile it into the leader's own status, the way a per-unit
        # AI error blocks its unit; the controller error and stand-down above
        # keep precedence.
        self._reconcile_aggregate_status()

    def _monitored_applications(self) -> list[str]:
        """Applications resolved as monitored, derived from persisted state.

        The principal is always monitored. Co-located applications are the ones
        with at least one observed unit in the tracker, intersected with the
        current watch-applications (``*`` means every co-located unit).
        Deriving from the tracker rather than an in-memory per-hook cache keeps
        the answer correct in every hook, not only inside a monitoring cycle.
        """
        watch = self._watch_applications()
        wildcard = "*" in watch
        tracked = {app_of(name) for name in self._status_tracker.units()}
        apps = []
        principal = self._get_principal_name()
        if principal:
            apps.append(principal)
        for app in sorted(tracked):
            if app == principal:
                continue
            if wildcard or app in watch:
                apps.append(app)
        return apps

    def _machine_id(self) -> str | None:
        """This unit's machine id (JUJU_MACHINE_ID), via the ops JujuContext.

        Returns None when the full hook environment is absent (for example in
        unit tests). Callers treat that as a hard failure rather than skipping
        host filtering, so a unit with no host identity is never monitored.
        """
        try:
            return JujuContext.from_environ().machine_id
        except ValueError:
            return None

    def _prerequisite_error(self) -> str | None:
        """Return a blocked-status message while the controller is unusable.

        Only applies when the operator has opted in to watching co-located
        units, since the default path needs no controller. Credentials are
        checked first, then whether the controller accepts them. A missing
        agent.conf or an unreachable controller is treated as transient and
        left to the monitoring path, matching the k8s charm.
        """
        if not self._watch_applications():
            return None

        if not self._has_controller_credentials():
            return CREDENTIALS_REQUIRED

        # The FullStatus fetched here is reused by the rest of the hook.
        try:
            self._full_status()
        except ControllerAuthError:
            return CREDENTIALS_REJECTED
        except Exception as e:
            logger.debug("controller prerequisite check failed: %s", e)
            return None
        return None

    def _fetch_co_located_statuses(self) -> tuple[dict[str, dict], list[str]]:
        """Fetch statuses of co-located units, and any other Jaime units.

        Returns ``(statuses, other_jaime)``. ``statuses`` is filtered to this
        unit's machine and excludes Jaime itself; the principal is excluded
        too because it is already observed by ``_principal_observations``, and
        processing it twice per cycle would corrupt its incident counters.
        """
        full = self._full_status()

        machine = self._machine_id()
        if not machine:
            # Fail closed: without a host identity we cannot guarantee the
            # host-only boundary, and reporting a remote unit with this
            # machine's evidence is worse than reporting nothing.
            raise ControllerError("could not determine this unit's machine id")
        other_jaime = self._other_jaime_units(full, machine)

        watch = self._watch_applications()
        # "*" means every co-located unit. The shared extractor already treats
        # an empty watch list as "all applications"; k8s never passes empty,
        # so reusing that here does not change the k8s charm.
        watch_filter = [] if "*" in watch else watch

        exclude = [self.app.name]
        principal_app = self._get_principal_name()
        if principal_app:
            exclude.append(principal_app)

        statuses = extract_unit_statuses(full, watch_applications=watch_filter, exclude_applications=exclude)
        statuses = {name: info for name, info in statuses.items() if info.get("machine") == machine}
        return statuses, other_jaime

    def _other_jaime_units(self, full_status: dict, machine: str | None) -> list[str]:
        """Other Jaime units co-located on this machine, if any.

        They can only be seen through the controller, so this is empty on the
        credential-free default path. Two Jaime units on one host watching the
        same co-located unit would otherwise open duplicate incidents for the
        same fault; Phase 7 deduplicates them through the ``cluster`` peer
        relation (Decision 5), see ``_same_machine_dedup``.
        """
        if not machine:
            return []
        all_units = extract_unit_statuses(full_status)
        return sorted(
            name
            for name, info in all_units.items()
            if name != self.unit.name and app_of(name) == self.app.name and info.get("machine") == machine
        )

    def _peer_monitored_apps(self, relation, peer_name: str) -> set:
        """The applications a peer has published as monitored, or ``set()``.

        Read from the peer's own databag ``state`` (Decision 6). Empty when the
        peer has not published yet, so an unknown peer is not assumed to watch
        anything: standing down is destructive (it closes incidents), so it takes
        a confirmed overlap, not a guess.
        """
        peer = next((unit for unit in relation.units if unit.name == peer_name), None)
        if peer is None:
            return set()
        state = deserialize(relation.data[peer].get("state", ""))
        return set(state.get("monitored_apps") or [])

    def _dedup_candidates(self, other_jaime: list[str], co_located_units: set[str]) -> list:
        """Co-located peers that watch at least one of the same co-located units.

        A peer counts only when it is on the ``cluster`` relation and its
        published ``monitored_apps`` overlaps the applications of
        ``co_located_units``; an unpublished peer does not count, because an
        unconfirmed overlap must not close incidents.
        """
        relation = self._cluster_relation()
        if relation is None:
            return []
        peer_names = {unit.name for unit in relation.units}
        local_apps = {app_of(unit) for unit in co_located_units}
        return [
            peer
            for peer in other_jaime
            if peer in peer_names and self._peer_monitored_apps(relation, peer) & local_apps
        ]

    def _same_machine_dedup(self, other_jaime: list[str], co_located_units: set[str]) -> str | None:
        """Return the peer this unit stands down for, or None when this unit acts.

        Only a peer that watches at least one of the same co-located units counts
        (:meth:`_dedup_candidates`). A peer watching a different application does
        not make this unit stand down for units it alone watches, and a peer that
        has not published is not counted at all. With no relation, or no
        overlapping lower-named peer, this unit keeps acting (Decision 5).
        """
        actor = co_located_actor(self.unit.name, self._dedup_candidates(other_jaime, co_located_units))
        if actor is None or actor == self.unit.name:
            return None
        return actor

    def _peer_covered_units(self, peer_name: str, co_located_units: set[str]) -> set[str]:
        """The co-located units the acting peer is known to watch.

        Only these are stood down and retired: a peer that shares one application
        does not cover the other co-located units this unit alone watches, so
        closing those would leave them unmonitored.
        """
        relation = self._cluster_relation()
        if relation is None:
            return set()
        apps = self._peer_monitored_apps(relation, peer_name)
        return {unit for unit in co_located_units if app_of(unit) in apps}

    def _report_stand_down(self, acting_peer: str) -> None:
        """Say in the unit status that another peer is handling the co-located units."""
        logger.warning("standing down for co-located units: %s acts on this machine", acting_peer)
        if isinstance(self.unit.status, ActiveStatus) and self.unit.status.message.startswith("Ready"):
            self.unit.status = ActiveStatus(
                f"{self._ready_message()}; standing down for co-located units ({acting_peer} acts on this machine)"
            )

    def _retire_stood_down(self, units: set[str]) -> None:
        """Close incidents for units this unit no longer acts for (Decision 5).

        Filtering the observations stops new incidents, but an incident opened
        before the peer relation formed, or before a lower-named peer appeared,
        would otherwise stay open in the tracker and keep being published as a
        fresh cluster member every cycle. Closing it retires this unit's
        contribution; if the unit is still unhealthy when this unit resumes
        acting, a new incident opens then.
        """
        ts = utc_now_iso()
        for unit_name in sorted(units):
            incident_dict = self._status_tracker.current_incident(unit_name)
            if not incident_dict or not self._status_tracker.has_open_incident(unit_name):
                continue
            closed = Incident.from_dict(incident_dict).close()
            self._status_tracker.close_incident(unit_name, closed.to_dict())
            self._log_event(
                logging.INFO,
                "incident-closed",
                ts,
                unit=unit_name,
                reason="standing down",
                incident=closed.to_dict(),
            )
            self._audit(
                "incident-closed",
                ts,
                unit=unit_name,
                reason="standing down",
                incident_id=closed.id,
                closed_at=closed.closed_at,
            )

    def _principal_observations(self) -> list[tuple[str, str, str, str]]:
        """Principal observations from goal-state: ``(unit, status, since, message)``.

        Returns an empty list when goal-state cannot be read.
        """
        # Build the set of units actually related to this Jaime instance.
        # This filter is load-bearing, not defensive: goal-state returns the
        # same content under both the 'principal' and 'juju-info' endpoints,
        # so without it a co-located sibling subordinate would be read as if
        # it were this unit's principal.
        own_principal_units: set[str] = set()
        for rel in self.model.relations.get("principal", []):
            for unit in rel.units:
                own_principal_units.add(unit.name)

        watched = self._watch_statuses()
        observations: list[tuple[str, str, str]] = []
        try:
            gs = goal_state()
            principal_relations = gs.relations.get("principal", {})
            for unit_name, goal in principal_relations.items():
                if "/" not in unit_name:
                    continue
                if own_principal_units and unit_name not in own_principal_units:
                    continue
                status = goal.status
                observations.append((unit_name, status, goal.since.isoformat()))
        except Exception as e:
            logger.warning("could not read principal goal-state: %s", e)
            return []

        # goal-state carries only the status name and timestamp, not the
        # free-text message shown by `juju status`. When the operator has
        # configured controller credentials, enrich watched observations with
        # that message so it reaches the report. Connected only when a watched
        # status is present, so a healthy principal never opens a controller
        # connection.
        messages = {}
        if any(status in watched for _, status, _ in observations):
            messages = self._principal_status_messages()

        return [
            (unit_name, status, since_iso, messages.get(unit_name, "")) for unit_name, status, since_iso in observations
        ]

    def _principal_status_messages(self) -> dict[str, str]:
        """Workload status messages for the principal unit, keyed by unit name.

        The principal is monitored from goal-state, which has no message. When
        controller credentials are configured, the message is read from
        ``Client.FullStatus`` so the report can carry the reason Juju shows
        (e.g. "Please initialize OpenBao or integrate with an auto-unseal
        provider"). Returns an empty mapping — leaving the goal-state path
        unchanged — when credentials are absent, the principal cannot be
        resolved, or the controller is unreachable.
        """
        principal_app = self._get_principal_name()
        if not principal_app:
            return {}

        def messages(full_status):
            statuses = extract_unit_statuses(full_status, watch_applications=[principal_app])
            return {name: info.get("message", "") for name, info in statuses.items() if info.get("message")}

        return self._full_status_query(messages, {}, "principal status messages")

    # ------------------------------------------------------------------
    # Substrate hooks used by CoreMixin
    # ------------------------------------------------------------------

    def _collect_context(self, unit_name: str, from_time: datetime.datetime | None) -> dict:
        """Collect local diagnostic context on the machine (plan-driven)."""
        context = collect_context(
            unit_name,
            self.model.config.get("log-window-minutes", 30),
            self.model.config.get("max-context-lines", 500),
            from_time=from_time,
            diagnostics_plan=read_diagnostics_file(self._diagnostics_path),
        )
        self._add_principal_controller_details(context)
        return context

    def _add_principal_controller_details(self, context: dict) -> None:
        """Add the principal's charm details and live config to a report context.

        Best-effort: both are left out (and the report omits those parts) when
        the principal cannot be resolved or the operator has not configured
        controller credentials. The principal's status is read from goal-state,
        which carries no channel, revision or config values, so the controller
        is the only source for them.
        """
        self._add_controller_details(context, self._get_principal_name())

    def _add_controller_details(self, context: dict, app: str) -> None:
        """Add ``app``'s charm details and live config to a report context.

        Best-effort, as ``_add_principal_controller_details``: both are omitted
        when the application cannot be resolved or controller credentials are
        absent.
        """
        if not app:
            return
        context["app_metadata"] = self._full_status_query(
            lambda full_status: extract_app_metadata(full_status, app),
            {},
            "app metadata",
        )
        context["juju_config"] = self._controller_query(
            lambda client: client.application_get(app).get("config", {}),
            {},
            "app config",
        )

    # ------------------------------------------------------------------
    # Cluster peer publication
    # ------------------------------------------------------------------

    def _cluster_relation(self):
        """The ``cluster`` peer relation, or None when it is not established yet."""
        try:
            return self.model.get_relation("cluster")
        except ModelError:
            return None

    def _publish_cluster_state(self) -> None:
        """Publish this unit's identity and per-application incident state.

        Written every monitoring cycle from ``_monitor`` (Decision 2). It is
        deliberately *not* published from a relation-changed handler: writing
        the databag there fires relation-changed on the peers, whose own writes
        fire it back, a feedback loop. The leader reads whatever is current on
        its own cycle instead (Decision 3). A no-op while the relation is
        absent, so the credential-free default path and unit tests without the
        relation are unchanged.
        """
        relation = self._cluster_relation()
        if relation is None:
            return

        monitored = set(self._monitored_applications())
        open_incidents = {}
        for unit_name, entry in self._status_tracker.entries():
            app = app_of(unit_name)
            if app not in monitored:
                continue
            incident = entry.get("incident") or {}
            if not incident or incident.get("closed_at") is not None:
                continue
            open_incidents[app] = incident_state(unit_name, entry)

        data = relation.data[self.unit]
        data["state"] = serialize(build_state(self.unit.name, monitored, open_incidents, utc_now_iso()))

        # Drop evidence for applications that no longer have an open incident.
        for key in list(data.keys()):
            if key.startswith("evidence:") and key.split(":", 1)[1] not in open_incidents:
                del data[key]

    def _write_incident_report(self, unit_name, workload, first_seen, message, incident_id, versioned):
        """Write the report, then publish its bounded projection to peers.

        Publishing is best-effort: a peer-relation failure must never break the
        incident's own report.
        """
        context, path = super()._write_incident_report(unit_name, workload, first_seen, message, incident_id, versioned)
        try:
            self._publish_evidence(unit_name, context)
        except Exception as e:
            logger.debug("could not publish cluster evidence for %s: %s", unit_name, e)
        return context, path

    def _publish_evidence(self, unit_name: str, context: dict) -> None:
        """Publish a unit's bounded evidence digest, only while open and only when changed."""
        relation = self._cluster_relation()
        if relation is None:
            return
        app = app_of(unit_name)
        if app not in set(self._monitored_applications()):
            return

        evidence = bound_evidence(build_evidence(self.unit.name, app, context or {}))
        data = relation.data[self.unit]
        key = f"evidence:{app}"
        existing = data.get(key, "")
        if existing and deserialize(existing).get("hash") == evidence.get("hash"):
            return
        data[key] = serialize(evidence)

    # ------------------------------------------------------------------
    # Cluster aggregation (leader) and action hooks
    # ------------------------------------------------------------------

    def _read_cluster_data(self, relation) -> tuple[dict, dict]:
        """Read peers' published payloads: ``({unit: state}, {(unit, app): evidence})``.

        The leader's own unit databag is included, so its contribution is read
        the same way as a peer's.
        """
        states: dict = {}
        evidences: dict = {}
        for unit in list(relation.units) + [self.unit]:
            data = relation.data[unit]
            state = deserialize(data.get("state", ""))
            if state:
                states[unit.name] = state
            for key in list(data.keys()):
                if key.startswith("evidence:"):
                    evidences[(unit.name, key.split(":", 1)[1])] = deserialize(data.get(key, ""))
        return states, evidences

    def _app_is_multi_unit(self, app: str) -> bool:
        """Whether any peer also watches ``app`` (making this a multi-unit app).

        A peer that has not published its ``state`` yet is treated as a possible
        watcher, so the leader does not make a per-unit automatic call that the
        peer's later publication would turn into a second call for the same
        episode (Decision 8). Once a peer has published, only its actual
        ``monitored_apps`` count, so a peer watching a different application does
        not keep deferring this one.
        """
        relation = self._cluster_relation()
        if relation is None:
            return False
        for unit in relation.units:
            state = deserialize(relation.data[unit].get("state", ""))
            if not state:
                return True
            if app in (state.get("monitored_apps") or []):
                return True
        return False

    def _published_leader(self) -> str:
        """The leader unit name published in the application databag, or ''."""
        relation = self._cluster_relation()
        if relation is None:
            return ""
        return relation.data[self.app].get("leader", "")

    def _aggregate_entries(self) -> dict:
        """The aggregate entries, keyed by application, read from the application databag.

        Readable by every peer (the leader writes them); a follower uses them only
        to recognise a leader-owned incident and name the leader.
        """
        relation = self._cluster_relation()
        if relation is None:
            return {}
        return deserialize(relation.data[self.app].get("aggregate", "")) or {}

    def _save_aggregate_entries(self, entries: dict) -> None:
        relation = self._cluster_relation()
        if relation is None or not self.unit.is_leader():
            return
        # Each entry's shared conversation is trimmed to a byte budget before the
        # write, so a long conversation cannot exceed Juju's per-value limit and
        # fail the relation write (Decision 9).
        bounded = {app: bound_entry(entry) for app, entry in entries.items()}
        relation.data[self.app]["aggregate"] = serialize(bounded)

    def _collect_app_level_context(self, app: str, members: list) -> dict:
        """Application-level evidence for the cluster report, for one application.

        Only the charm's config schema/actions/metadata and the app's live
        config, not a full unit collection; the leader supplies this once for the
        whole application (Decision 6). The charm files are read from a unit of
        ``app`` local to the leader, so the report describes the monitored
        application rather than the leader's own principal.
        """
        unit = self._local_unit_for_app(app, members)
        if not unit:
            return {}
        context = {"charm_config": collect_charm_config(unit)}
        self._add_controller_details(context, app)
        return context

    def _local_unit_for_app(self, app: str, members: list) -> str:
        """A unit of ``app`` on this machine, or '' when none is local.

        The principal is resolved directly. A co-located application is resolved
        from the aggregate members, preferring the leader's own member and then
        any member whose charm files are readable here; a remote unit's files
        read as empty, so it is skipped rather than yielding the wrong report.
        """
        if app == self._get_principal_name():
            return self._principal_unit_name() or ""
        own = next((m for m in members if m.get("jaime_unit") == self.unit.name), None)
        ordered = ([own] if own else []) + list(members)
        seen: set[str] = set()
        for member in ordered:
            unit = member.get("monitored_unit", "")
            if not unit or unit in seen:
                continue
            seen.add(unit)
            if any(collect_charm_config(unit).values()):
                return unit
        return ""

    def _write_cluster_report(self, entry: dict, members: list) -> str:
        """Render and write the one cluster report; returns its path ('' on failure)."""
        app_level = self._collect_app_level_context(entry.get("app", ""), members)
        content = render_cluster_report(entry, members, app_level)
        name = f"{(entry.get('incident') or {}).get('id', '')}.md"
        path = report_path(self.model.config.get("report-dir", ""), name)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(content)
        except OSError as e:
            logger.warning("could not write cluster report for %s: %s", entry.get("app"), e)
            return ""
        return path

    def _write_cluster_report_for_entry(self, app: str, entry: dict, members: list, now_iso: str, reason: str) -> bool:
        """Render and write the entry's report, audit it, and record the file name.

        Returns whether the write succeeded. On failure ``report_file`` is left
        unset (on first write) or unchanged (on a refresh), so the next cycle
        retries: the call reads the report from disk, so the report must exist
        first, and a refresh's other recorded inputs must not be marked caught
        up until the write they describe has actually landed.
        """
        path = self._write_cluster_report(entry, members)
        if not path:
            return False
        entry["report_file"] = os.path.basename(path)
        self._audit(
            "report-generated",
            now_iso,
            unit=self.unit.name,
            cluster=True,
            app=app,
            incident_id=(entry.get("incident") or {}).get("id", ""),
            report_path=path,
            reason=reason,
        )
        return True

    def _entry_members_open(self, entry: dict, states: dict) -> bool:
        """Whether any recorded member still counts as open for the entry's app.

        Keeps an open aggregate alive, so a temporary drop in the watcher set (a
        peer leaving the relation) does not close it as recovered and then reopen
        it — a second call for one episode. A recorded member **absent** from the
        published state is treated as still open: leaving the peer relation is not
        proof of recovery, and closing on it would let a returning peer open a
        fresh episode and call again. A permanently removed member therefore keeps
        the entry open until an explicit ``reset``.
        """
        app = entry.get("app", "")
        for jaime_unit, incident_id in (entry.get("members") or {}).items():
            state = states.get(jaime_unit)
            if state is None:
                return True
            incident = (state.get("open_incidents") or {}).get(app)
            if incident and incident.get("incident_id") == incident_id:
                return True
        return False

    def _consume_pending_auto_suggest(self, app: str) -> None:
        """Clear the deferred per-unit intent this application's aggregate call answers.

        A unit that opened an incident before peer membership was known defers
        its own automatic call (``pending_auto_suggest``, Decision 8). Once the
        leader's aggregate entry makes the application's one call, that intent is
        consumed: without clearing it, an application that later resolves to
        single-unit would resume the per-unit call and duplicate the aggregate's.
        Called at the claim, before the provider runs, so a failed call consumes
        it too.
        """
        for unit_name, _entry, incident_dict in self._status_tracker.incidents():
            if app_of(unit_name) != app:
                continue
            incident = Incident.from_dict(incident_dict)
            if incident.pending_auto_suggest:
                self._status_tracker.update_incident(unit_name, incident.with_pending_auto_suggest(False).to_dict())

    def _make_cluster_call(self, app: str, entry: dict, now_iso: str) -> None:
        """Perform the entry's one automatic provider call and mark it done.

        The caller has already persisted an ``in_progress`` claim and written the
        report; the provider reads that stored report, never the live context.
        ``call_state`` becomes ``done`` whether the call succeeded or errored, so
        the episode is attempted exactly once.
        """
        incident_id = (entry.get("incident") or {}).get("id", "")
        report_content = self._aggregate_report_content(entry)
        suggestion = self._run_mode_logic(report_content, block_on_error=False) if report_content else None
        if suggestion is not None:
            incident = Incident.from_dict(entry["incident"]).append_turn(Turn.from_suggestion(suggestion))
            incident = incident.prune_turns()
            entry["incident"] = incident.to_dict()
            # Record the report inputs this answer was based on (the report file
            # name is stable, so this is what tells a refreshed report from it),
            # and clear any prior failure now that a call has succeeded.
            entry["suggestion_hash"] = entry.get("members_hash", "")
            entry.pop("ai_error", None)
            turn = incident.turns[-1]
            usage = turn.usage.to_dict() if turn.usage is not None else None
            self._audit(
                "suggestion-generated",
                now_iso,
                unit=self.unit.name,
                cluster=True,
                app=app,
                incident_id=incident_id,
                turn_id=turn.id,
                usage=usage,
            )
        elif self._last_ai_error:
            entry["ai_error"] = self._last_ai_error
        entry["call_state"] = CALL_STATE_DONE
        entry["reported"] = True
        entry["updated_at"] = now_iso

    def _aggregate(self) -> None:
        """Leader only: keep one aggregate entry per monitored application and make its call.

        Runs every monitoring cycle; reads whatever the peers have currently
        published (Decision 3, no wait) and marks stale peers in the report. The
        report is rebuilt whenever its inputs change, and the automatic call is
        claimed in the databag before the provider is invoked, so a crash or a
        leadership change between the call and the save cannot duplicate it.
        """
        relation = self._cluster_relation()
        if relation is None or not self.unit.is_leader():
            return
        now = utc_now()
        now_iso = now.isoformat()
        failure_timeout = self.model.config.get("failure-timeout-minutes", 5)
        states, evidences = self._read_cluster_data(relation)
        entries = self._aggregate_entries()
        app_data = relation.data[self.app]
        if app_data.get("leader", "") != self.unit.name:
            app_data["leader"] = self.unit.name

        changed = False
        for app in self._monitored_applications():
            watchers = {self.unit.name} | {
                name for name, state in states.items() if app in (state.get("monitored_apps") or [])
            }
            members = build_members(app, states, evidences, failure_timeout, now) if len(watchers) >= 2 else []
            entry = entries.get(app)
            if not members:
                # Only close when the recorded members have really recovered; a
                # temporary loss of watchers must not close a still-open episode.
                if entry and entry.get("closed_at") is None and not self._entry_members_open(entry, states):
                    entry["closed_at"] = now_iso
                    entry["updated_at"] = now_iso
                    entries[app] = entry
                    changed = True
                    self._audit(
                        "incident-closed",
                        now_iso,
                        unit=self.unit.name,
                        cluster=True,
                        app=app,
                        incident_id=(entry.get("incident") or {}).get("id", ""),
                        reason="recovered",
                        closed_at=now_iso,
                    )
                continue

            members_map = member_map(members)
            mode = mode_for(len(members_map))
            fingerprint = members_fingerprint(members)
            if entry is None or entry.get("closed_at") is not None:
                entry = entry_new(app, self.unit.name, members, now_iso)
                entry["members_hash"] = fingerprint
                entries[app] = entry
                changed = True
                self._audit(
                    "incident-start",
                    now_iso,
                    unit=self.unit.name,
                    cluster=True,
                    app=app,
                    incident_id=(entry.get("incident") or {}).get("id", ""),
                    workload=entry.get("mode", ""),
                    members=sorted(members_map),
                )
                self._write_cluster_report_for_entry(app, entry, members, now_iso, "open")
            elif (
                entry.get("members") != members_map
                or entry.get("mode") != mode
                or entry.get("leader") != self.unit.name
                or entry.get("members_hash") != fingerprint
                or not self._aggregate_report_content(entry)
            ):
                # Members, mode, ownership, changed evidence/staleness or a
                # missing report all require a rewrite; the automatic call itself
                # is one-per-episode and is never triggered from here.
                entry["members"] = members_map
                entry["mode"] = mode
                entry["leader"] = self.unit.name
                entry["updated_at"] = now_iso
                entries[app] = entry
                changed = True
                if self._write_cluster_report_for_entry(app, entry, members, now_iso, "refresh"):
                    # ``members_hash`` advances only once the report it describes
                    # has actually been written: a failed write must keep the old
                    # hash, so the mismatch here still triggers a retry next cycle
                    # (the old report also keeps being served up to the call in
                    # the meantime, exactly as before the write was attempted).
                    entry["members_hash"] = fingerprint

            # Automatic call: claim in the databag before invoking the provider.
            # The report must exist first; a failed write leaves the call pending
            # and it is attempted once the write succeeds. A stuck ``in_progress``
            # claim is never retried here (Decision 9); ``reset`` is the recovery.
            if call_is_due(entry) and self._aggregate_report_content(entry):
                entry["call_state"] = CALL_STATE_IN_PROGRESS
                entry["call_claimed_at"] = now_iso
                entries[app] = entry
                self._save_aggregate_entries(entries)
                # This application's one call answers any per-unit intent this
                # unit deferred while membership was unknown; consume it before
                # the provider runs so a failure does not leave it pending.
                self._consume_pending_auto_suggest(app)
                self._make_cluster_call(app, entry, now_iso)
                entries[app] = entry
                changed = True

        if changed:
            self._save_aggregate_entries(entries)

    def _app_has_open_aggregate(self, app: str) -> bool:
        """Whether an open aggregate entry already exists for ``app``.

        An open aggregate makes the application's episode leader-owned even
        while the watcher set has temporarily dropped below two (a peer
        leaving the relation), so both the automatic-call path and the
        action-redirect path must treat it the same way.
        """
        return any(
            entry.get("closed_at") is None for entry in self._aggregate_entries().values() if entry.get("app") == app
        )

    def _auto_suggest_enabled(self, unit_name: str) -> bool:
        """A multi-unit application's automatic call belongs to the leader (Decision 8).

        Also false while an open aggregate entry exists for the application, so a
        temporary drop in the watcher set (a peer leaving the relation) does not
        hand the call back to the per-unit path and duplicate it when the peer
        returns.
        """
        app = app_of(unit_name)
        if self._app_is_multi_unit(app):
            return False
        return not self._app_has_open_aggregate(app)

    def _leader_redirect(self, unit_name: str, incident: dict):
        """Redirect a follower's action for a leader-owned incident (Decision 11).

        Leader-owned also while an open aggregate entry exists for the
        application, even if the watcher set has temporarily dropped below two
        (matching :meth:`_auto_suggest_enabled`), so a follower cannot serve a
        shared episode's incident locally just because it briefly looks
        single-unit.
        """
        app = app_of(unit_name)
        if not self._app_is_multi_unit(app) and not self._app_has_open_aggregate(app):
            return None
        if self.unit.is_leader():
            return None
        return self._published_leader() or ""

    def _aggregate_open(self) -> list:
        if not self.unit.is_leader():
            return []
        apps = set(self._monitored_applications())
        return [e for e in self._aggregate_entries().values() if e.get("closed_at") is None and e.get("app") in apps]

    def _aggregate_lookup(self, incident_id: str):
        for entry in self._aggregate_entries().values():
            if (entry.get("incident") or {}).get("id") == incident_id:
                return entry
        return None

    def _aggregate_id_for_member(self, per_unit_incident_id: str) -> str:
        """The aggregate incident id a per-unit incident belongs to, or ''.

        The leader resolves incidents by aggregate id, so a follower's rejected
        action prints this id (from the shared member map) rather than its own
        per-unit id, which the leader cannot look up.
        """
        if not per_unit_incident_id:
            return ""
        for entry in self._aggregate_entries().values():
            if per_unit_incident_id in (entry.get("members") or {}).values():
                return (entry.get("incident") or {}).get("id", "")
        return ""

    def _aggregate_report_content(self, entry: dict) -> str:
        name = entry.get("report_file") or f"{(entry.get('incident') or {}).get('id', '')}.md"
        path = report_path(self.model.config.get("report-dir", ""), name)
        try:
            with open(path) as f:
                return f.read()
        except OSError:
            return ""

    def _aggregate_save(self, entry: dict) -> None:
        entries = self._aggregate_entries()
        entries[entry["app"]] = entry
        self._save_aggregate_entries(entries)

    def _aggregate_incident_records(self) -> list:
        """Incident records for the shared aggregate entries, shaped like ``list-incidents``.

        Leader-only: the aggregate entry lives in the application databag, so the
        unit that currently owns it lists it regardless of which unit wrote the
        audit rows. Included open and closed, so the history survives a leader
        change and a ``reset``.
        """
        if not self.unit.is_leader():
            return []
        records = []
        for entry in self._aggregate_entries().values():
            incident = entry.get("incident") or {}
            records.append(
                {
                    "incident_id": incident.get("id", ""),
                    "unit": entry.get("app", ""),
                    "workload": entry.get("mode", ""),
                    "status_message": "",
                    "first_seen": entry.get("opened_at", ""),
                    "status_since": "",
                    "opened_at": entry.get("opened_at", ""),
                    "report_path": entry.get("report_file", ""),
                    "closed_at": entry.get("closed_at"),
                    "status": "open" if entry.get("closed_at") is None else "closed",
                    "cluster": True,
                    "call_state": entry.get("call_state", ""),
                    "ai_error": entry.get("ai_error", ""),
                }
            )
        return records

    def _aggregate_live_incident_ids(self) -> set:
        """Incident ids of the currently tracked per-app aggregate entries.

        Readable from any peer (the application databag), not leader-gated:
        ``list-incidents`` needs it to distinguish a historical episode (only
        on the audit log) from the one currently live, regardless of which
        unit happens to serve the action.
        """
        return {
            (entry.get("incident") or {}).get("id", "")
            for entry in self._aggregate_entries().values()
            if (entry.get("incident") or {}).get("id", "")
        }

    def _reset_cluster_state(self) -> None:
        """Close the leader's open aggregate entries and republish this unit's state.

        ``reset`` clears the local tracker and audit log; the shared application
        databag is separate, so without this the aggregate would stay open in
        ``show-status`` and remain the cached target of ``get-suggestion``.
        """
        if self.unit.is_leader():
            entries = self._aggregate_entries()
            now_iso = utc_now_iso()
            changed = False
            for app, entry in entries.items():
                if entry.get("closed_at") is not None:
                    continue
                entry["closed_at"] = now_iso
                entry["updated_at"] = now_iso
                changed = True
                self._audit(
                    "incident-closed",
                    now_iso,
                    unit=self.unit.name,
                    cluster=True,
                    app=app,
                    incident_id=(entry.get("incident") or {}).get("id", ""),
                    reason="manual reset",
                    closed_at=now_iso,
                )
            if changed:
                self._save_aggregate_entries(entries)
        self._publish_cluster_state()

    def _aggregate_ai_error(self) -> str:
        """The stored failure reason of an open aggregate entry, or ''.

        The automatic cluster call uses the non-blocking error mode, so its
        failure is not reflected in a unit status by itself; the leader
        reconciles it into its own status on each monitoring pass (see
        :meth:`_monitor`). It is cleared when a later call or an explicit
        ``ask``/``get-suggestion`` succeeds.
        """
        for entry in self._aggregate_open():
            reason = entry.get("ai_error", "")
            if reason:
                return reason
        return ""

    def _reconcile_aggregate_status(self) -> None:
        """Block the leader's own status while an open aggregate call has failed."""
        reason = self._aggregate_ai_error()
        if reason:
            self.unit.status = BlockedStatus(reason)

    def _aggregate_status_records(self) -> list:
        records = []
        for entry in self._aggregate_open():
            incident = entry.get("incident") or {}
            records.append(
                {
                    "unit": entry.get("app", ""),
                    "cluster": True,
                    "application": entry.get("app", ""),
                    "mode": entry.get("mode", ""),
                    "leader": entry.get("leader", ""),
                    "members": sorted((entry.get("members") or {}).keys()),
                    "workload": entry.get("mode", ""),
                    "incident-id": incident.get("id", ""),
                    "incident-opened-at": entry.get("opened_at", ""),
                    "last-reported": entry.get("updated_at", ""),
                    "call-state": entry.get("call_state", ""),
                    "ai-error": entry.get("ai_error", ""),
                }
            )
        return records

    def _aggregate_turns(self, incident_id: str):
        if not self.unit.is_leader():
            return None
        entry = self._aggregate_lookup(incident_id)
        if entry is None:
            return None
        incident = Incident.from_dict(entry.get("incident") or {})
        return [turn.to_dict() for turn in incident.turns]

    def _aggregate_all_usage(self) -> list:
        if not self.unit.is_leader():
            return []
        usage = []
        for entry in self._aggregate_entries().values():
            incident = Incident.from_dict(entry.get("incident") or {})
            for turn in incident.turns:
                if turn.usage is None:
                    continue
                record = turn.usage.to_dict()
                record["incident_id"] = incident.id
                record["timestamp"] = turn.generated_at
                usage.append(record)
        return usage

    # ------------------------------------------------------------------
    # Diagnostics plan
    # ------------------------------------------------------------------

    def _on_principal_joined(self, event):
        logger.info("principal relation joined: %s", event.relation)
        error = self._ensure_diagnostics()
        if error:
            self.unit.status = BlockedStatus(error)
        elif not self._get_principal_name():
            self.unit.status = ActiveStatus("no principal to diagnose")
        else:
            self.unit.status = ActiveStatus("Ready")

    def _on_principal_changed(self, event):
        logger.info("principal relation changed: %s", event.relation)

    def _on_principal_broken(self, event):
        logger.info("principal relation broken: %s", event.relation)
        self.unit.status = MaintenanceStatus("principal relation removed")

    def _ensure_diagnostics(self) -> str | None:
        """Write the diagnostics plan: the operator's when set, else a generated one.

        Returns a blocked-status message when the operator plan is invalid.
        """
        diagnostics_raw = self.model.config.get("diagnostics", "")

        if diagnostics_raw:
            error = self._apply_diagnostics_config(diagnostics_raw)
            if error is None:
                self._stored.diagnostics_from_config = True
            return error
        self._stored.diagnostics_from_config = False
        self._generate_diagnostics()
        return None

    def _apply_diagnostics_config(self, diagnostics_raw) -> str | None:
        """Validate and write an operator plan; return an error message on failure."""
        try:
            plan = json.loads(diagnostics_raw)
        except json.JSONDecodeError as e:
            logger.error("diagnostics config is not valid JSON: %s", e)
            return "invalid diagnostics config (not JSON)"

        errors = validate_diagnostics(plan)
        if errors:
            logger.error("diagnostics config validation failed: %s", errors)
            return f"invalid diagnostics config: {errors[0]}"

        write_diagnostics_file(plan, self._diagnostics_path)
        logger.info("monitoring plan written to %s", self._diagnostics_path)
        return None

    def _generate_diagnostics(self) -> None:
        """Generate the plan via the AI provider, falling back to an empty plan."""
        principal_name = self._get_principal_name()
        if not principal_name:
            logger.warning("no principal name available, skipping diagnostics generation")
            return

        provider, _ = self._get_ai_provider()
        if provider is None:
            logger.info("no AI provider configured, writing empty monitoring plan")
            write_diagnostics_file(make_empty_plan(principal_name), self._diagnostics_path)
            return

        logger.info("generating diagnostics plan for '%s'", principal_name)
        try:
            prompt = build_prompt(principal_name)
            response, _ = provider.generate(prompt)
            logger.info("Diagnostics plan generated successfully")
            logger.debug("Diagnostics plan AI response:\n%s", response)

            # Gemini may wrap the JSON in markdown fences despite being asked not to.
            stripped = response.strip()
            if stripped.startswith("```"):
                lines = stripped.splitlines()
                inner = "\n".join(lines[1:-1]) if lines[-1].strip() == "```" else "\n".join(lines[1:])
                stripped = inner.strip()

            if not stripped:
                raise ValueError("AI provider returned an empty response")

            plan = json.loads(stripped)
            plan["generated_at"] = utc_now_iso()
        except Exception as e:
            logger.error("Diagnostics plan generation failed: %s — falling back to empty plan", e)
            write_diagnostics_file(make_empty_plan(principal_name), self._diagnostics_path)
            return

        errors = validate_diagnostics(plan)
        if errors:
            logger.error("AI generated invalid monitoring plan: %s — falling back to empty plan", errors)
            plan = make_empty_plan(principal_name)
        else:
            logger.info("AI-generated monitoring plan written to %s", self._diagnostics_path)
        write_diagnostics_file(plan, self._diagnostics_path)

    def _principal_relations(self) -> list:
        """The ``principal`` relations, or none when the model cannot be read."""
        try:
            return list(self.model.relations.get("principal", []))
        except ModelError as e:
            logger.debug("could not read the principal relation: %s", e)
            return []

    def _get_principal_name(self):
        relations = self._principal_relations()
        return relations[0].app.name if relations else None

    # ------------------------------------------------------------------
    # Actions (machine-specific)
    # ------------------------------------------------------------------

    def _principal_unit_name(self):
        """Name of the first related principal unit, or None."""
        for rel in self._principal_relations():
            units = list(rel.units)
            if units:
                return units[0].name
        return None

    def _on_action_collect_context(self, event):
        """Collect a bounded context bundle for the principal and write it to disk."""
        logger.info("collect-context action invoked")
        unit = self._principal_unit_name()
        if not unit:
            event.fail("no principal unit related")
            return

        with self._hook_cache():
            context = self._collect_context(unit, None)
        path = os.path.join(self._context_dir, f"{unit.replace('/', '-')}-context.json")
        try:
            os.makedirs(self._context_dir, exist_ok=True)
            with open(path, "w") as f:
                json.dump(context, f, indent=2, default=str)
        except Exception as e:
            event.fail(f"could not write context bundle: {e}")
            return
        event.set_results({"unit": unit, "context-path": path})


if __name__ == "__main__":
    main(JaimeCharm)
