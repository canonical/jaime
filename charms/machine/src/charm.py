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

from jaime.cluster import (
    bound_evidence,
    build_evidence,
    build_state,
    deserialize,
    incident_state,
    serialize,
)
from jaime.collector import collect_context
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
from jaime.names import app_of
from jaime.principal import StatusTracker
from jaime.timeutil import utc_now_iso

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
        self.framework.observe(self.on.cluster_relation_joined, self._on_cluster_relation_changed)
        self.framework.observe(self.on.cluster_relation_changed, self._on_cluster_relation_changed)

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
        lower_peer = self._same_machine_dedup(other_jaime)
        if lower_peer is not None:
            observations = [obs for obs in observations if obs[0] not in co_located_units]

        self._process_units(observations)
        self._publish_cluster_state()
        if error_status is not None:
            self.unit.status = error_status
            return
        if lower_peer is not None:
            self._report_stand_down(lower_peer)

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

    def _same_machine_dedup(self, other_jaime: list[str]) -> str | None:
        """Return the peer this unit stands down for, or None when this unit acts.

        Only peers on the ``cluster`` relation that are co-located on this
        machine count. With no relation, or no lower-named co-located peer, this
        unit keeps acting for the co-located units (Decision 5).
        """
        relation = self._cluster_relation()
        if relation is None:
            return None
        peer_names = {unit.name for unit in relation.units}
        co_located = [peer for peer in other_jaime if peer in peer_names]
        actor = co_located_actor(self.unit.name, co_located)
        if actor is None or actor == self.unit.name:
            return None
        return actor

    def _report_stand_down(self, acting_peer: str) -> None:
        """Say in the unit status that another peer is handling the co-located units."""
        logger.warning("standing down for co-located units: %s acts on this machine", acting_peer)
        if isinstance(self.unit.status, ActiveStatus) and self.unit.status.message.startswith("Ready"):
            self.unit.status = ActiveStatus(
                f"{self._ready_message()}; standing down for co-located units ({acting_peer} acts on this machine)"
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
        principal_app = self._get_principal_name()
        if not principal_app:
            return
        context["app_metadata"] = self._full_status_query(
            lambda full_status: extract_app_metadata(full_status, principal_app),
            {},
            "principal app metadata",
        )
        context["juju_config"] = self._controller_query(
            lambda client: client.application_get(principal_app).get("config", {}),
            {},
            "principal config",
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

    def _on_cluster_relation_changed(self, event):
        logger.debug("cluster relation changed: %s", event.relation)
        with self._hook_cache():
            self._publish_cluster_state()

    def _publish_cluster_state(self) -> None:
        """Publish this unit's identity and per-application incident state.

        Written every monitoring cycle; the unit databag is the only channel to
        peers. A no-op while the relation is absent, so the credential-free
        default path and unit tests without the relation are unchanged.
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
