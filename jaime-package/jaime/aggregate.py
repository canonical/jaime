"""Leader aggregation for clustered operation (Phase 7).

The machine charm's leader keeps one **aggregate entry per monitored
application** in the peer application databag and makes the single automatic
provider call for it, whether exactly one member is unhealthy (``single``) or
two or more are (``cluster``). This module holds the Juju-free pieces:

- the entry model (built on the existing :class:`jaime.incident.Incident` so
  turns, suggestions and usage are reused);
- :func:`build_members`, which turns the peers' published ``state`` and
  ``evidence:<app>`` payloads into per-member records with stale labels; and
- :func:`render_cluster_report`, the one cluster report the leader writes.

Decisions it implements are in ``specs/261030-feature-clustered-operation/``
(Decisions 3, 6, 8 and 9).
"""

import hashlib
import json
import logging

from jaime.cluster import is_stale, serialize
from jaime.incident import Incident
from jaime.redact import redact_text
from jaime.report import render_app_level_sections
from jaime.timeutil import utc_now_iso

logger = logging.getLogger(__name__)

MODE_SINGLE = "single"
MODE_CLUSTER = "cluster"

# The aggregate's automatic-call state machine (Decision 9). The claim is
# persisted before the provider call, so a crash or a lost leadership between
# the call and the save does not silently allow a second call. It is not
# auto-retried: ``in_progress`` observed on a later cycle proves only that the
# ``done`` save did not land, not that the call itself never happened, so
# retrying could duplicate a call that already succeeded. ``reset`` is the
# explicit recovery: it closes the entry, and a still-unhealthy application
# opens a fresh episode, and claim, next cycle.
CALL_STATE_PENDING = "pending"
CALL_STATE_IN_PROGRESS = "in_progress"
CALL_STATE_DONE = "done"

# Bound on one aggregate entry's serialized size. The entry carries the
# aggregate incident's conversation (up to ``MAX_TURNS`` turns, each an LLM
# description and its commands) and is written to the application databag
# alongside every other application's entry, so an unbounded conversation of
# long provider responses could exceed Juju's per-value limit, fail the relation
# write and lose the leader's aggregate state. Each entry is trimmed to this
# before it is written; only the shared copy is bounded (Decision 9).
AGGREGATE_ENTRY_BUDGET_BYTES = 8 * 1024

# Last-resort cap for one turn's text fields when even the kept turns exceed the
# budget (a single very long provider response).
_TURN_FIELD_CAP = 2000
_TURN_COMMANDS_CAP = 100


def mode_for(member_count: int) -> str:
    """``cluster`` once two or more members are unhealthy together, else ``single``."""
    return MODE_CLUSTER if member_count >= 2 else MODE_SINGLE


def entry_new(app: str, leader: str, members: list[dict], opened_at: str = "") -> dict:
    """A fresh aggregate entry for one application."""
    member_map = {member["jaime_unit"]: member["per_unit_incident_id"] for member in members}
    incident = Incident.open()
    return {
        "app": app,
        "mode": mode_for(len(member_map)),
        "leader": leader,
        "members": member_map,
        "incident": incident.to_dict(),
        "report_file": "",
        "members_hash": "",
        "opened_at": opened_at or utc_now_iso(),
        "updated_at": opened_at or utc_now_iso(),
        "closed_at": None,
        "call_state": CALL_STATE_PENDING,
        "call_claimed_at": "",
        "reported": False,
        "ai_error": "",
    }


def member_map(members: list[dict]) -> dict:
    """``{jaime_unit: per_unit_incident_id}`` for the aggregate entry."""
    return {member["jaime_unit"]: member["per_unit_incident_id"] for member in members}


def _entry_size(entry: dict) -> int:
    """Serialized (redacted) size of an entry, as it is written to the databag."""
    return len(serialize(entry).encode("utf-8"))


def _truncate_turn(turn: dict) -> None:
    """Cap a turn's long text fields in place, as a last resort."""
    for field in ("question", "description"):
        value = turn.get(field) or ""
        if len(value) > _TURN_FIELD_CAP:
            turn[field] = value[:_TURN_FIELD_CAP] + " …[truncated]"
    commands = turn.get("commands")
    if isinstance(commands, list):
        turn["commands"] = [
            command[:_TURN_FIELD_CAP] + " …[truncated]"
            if isinstance(command, str) and len(command) > _TURN_FIELD_CAP
            else command
            for command in commands[:_TURN_COMMANDS_CAP]
        ]


def bound_entry(entry: dict, budget: int = AGGREGATE_ENTRY_BUDGET_BYTES) -> dict:
    """Return ``entry`` trimmed to ``budget`` serialized bytes for the databag.

    The shared conversation is the only unbounded part. The newest turns are the
    ones ``ask``, ``list-suggestions`` and the suggestion cache read, so the
    oldest are dropped first; if a single turn is still too large its text fields
    are capped, and if even that does not fit its text is dropped. This bounds the
    shared copy only (Decision 9): the reports on disk are regenerated from the
    evidence, not from the conversation.
    """
    if _entry_size(entry) <= budget:
        return entry
    incident = dict(entry.get("incident") or {})
    turns = [dict(turn) for turn in (incident.get("turns") or [])]

    def staged() -> dict:
        return {**entry, "incident": {**incident, "turns": turns}}

    while len(turns) > 1 and _entry_size(staged()) > budget:
        turns.pop(0)
    if _entry_size(staged()) > budget:
        for turn in turns:
            _truncate_turn(turn)
    # A single turn can still be oversized after truncation; blank its text, then
    # drop it, so the bound is guaranteed rather than best-effort.
    while _entry_size(staged()) > budget and turns:
        if len(turns) > 1:
            turns.pop(0)
            continue
        turns[0].pop("commands", None)
        turns[0]["question"] = ""
        turns[0]["description"] = ""
        if _entry_size(staged()) > budget:
            turns.pop(0)
    return staged()


def members_fingerprint(members: list[dict]) -> str:
    """A stable hash of the report's inputs, so it is rebuilt only when they change.

    Member incident ids alone do not change when a peer's evidence or stale label
    does, so the fingerprint includes the evidence hash and the stale flag.
    """
    payload = [
        {
            "jaime_unit": member.get("jaime_unit", ""),
            "monitored_unit": member.get("monitored_unit", ""),
            "workload": member.get("workload", ""),
            "status_message": member.get("status_message", ""),
            "per_unit_incident_id": member.get("per_unit_incident_id", ""),
            "stale": bool(member.get("stale")),
            "evidence_hash": (member.get("evidence") or {}).get("hash", ""),
        }
        for member in members
    ]
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def call_is_due(entry: dict) -> bool:
    """Whether the leader should attempt the aggregate's automatic call this cycle.

    ``pending`` is due; ``in_progress`` and ``done`` are not — an ``in_progress``
    claim is never auto-retried (Decision 9), since it may already have
    succeeded; ``reset`` is the explicit recovery. A closed entry is never due.
    """
    if not entry or entry.get("closed_at") is not None:
        return False
    state = entry.get("call_state")
    if state is None:
        # Entry written before ``call_state`` existed: ``reported`` means the
        # call was already attempted.
        return not entry.get("reported", False)
    return state == CALL_STATE_PENDING


def build_members(app: str, states: dict, evidences: dict, failure_timeout_minutes: int, now) -> list[dict]:
    """Per-member records for ``app`` from the peers' published payloads.

    ``states`` is ``{unit: state dict}`` and ``evidences`` is
    ``{(unit, app): evidence dict}``, both including the leader's own unit. A
    member is any unit whose ``state.open_incidents`` has an entry for ``app``.
    Its contribution is marked stale when its own ``published_at`` is older than
    ``2x`` its ``failure-timeout-minutes`` (Decision 3).
    """
    members = []
    for unit_name in sorted(states):
        state = states[unit_name] or {}
        incident = (state.get("open_incidents") or {}).get(app)
        if not incident:
            continue
        published = state.get("published_at", "")
        members.append(
            {
                "jaime_unit": unit_name,
                "monitored_unit": incident.get("unit", ""),
                "workload": incident.get("workload", ""),
                "status_message": incident.get("status_message", ""),
                "first_seen": incident.get("first_seen", ""),
                "status_since": incident.get("status_since", ""),
                "per_unit_incident_id": incident.get("incident_id", ""),
                "last_published": published,
                "stale": is_stale(published, failure_timeout_minutes, now),
                "evidence": evidences.get((unit_name, app)) or {},
            }
        )
    return members


_TIER2_TITLES = (
    ("processes", "Processes"),
    ("network_ports", "Network ports"),
    ("log_files", "Log files"),
    ("env_variables", "Environment variables"),
    ("snap_packages", "Snap packages"),
    ("snap_services", "Snap services"),
)

_TIER3_TITLES = (
    ("disk", "Disk usage"),
    ("memory", "Memory"),
    ("ss_connections", "Network connections"),
    ("firewall", "Firewall rules"),
)


def _fenced(lines: list[str], title: str, body: list[str]) -> None:
    if not body:
        return
    lines.append(f"### {title}")
    lines.append("```")
    lines.extend(str(item) for item in body)
    lines.append("```")
    lines.append("")


def _render_health_commands(lines: list[str], commands: list) -> None:
    if not commands:
        return
    lines.append("### Health commands")
    for item in commands:
        lines.append(f"- `$ {item.get('command', '')}` -> exit {item.get('returncode', 0)}")
        if item.get("stdout"):
            lines.append("  ```")
            lines.extend(f"  {line}" for line in item["stdout"])
            lines.append("  ```")
        if item.get("stderr"):
            lines.append("  ```")
            lines.extend(f"  {line}" for line in item["stderr"])
            lines.append("  ```")
    lines.append("")


def _render_evidence(lines: list[str], member: dict) -> None:
    unit = member.get("monitored_unit") or member["jaime_unit"]
    lines.append(f"## {unit} evidence")
    lines.append("")
    evidence = member.get("evidence") or {}
    if not evidence:
        lines.append("_No evidence published._")
        lines.append("")
        return

    tier1 = evidence.get("tier1") or {}
    _fenced(lines, "Errors/warnings", tier1.get("errors") or [])
    _fenced(lines, "Journal (errors/warnings)", tier1.get("journal") or [])
    _fenced(lines, "Failed systemd units", tier1.get("failed_systemd") or [])
    _fenced(lines, "Failed snap services", tier1.get("failed_snap_services") or [])
    for service, snap_lines in sorted((tier1.get("failed_snap_logs") or {}).items()):
        _fenced(lines, f"Snap logs: {service}", snap_lines)

    tier2 = evidence.get("tier2") or {}
    for key, title in _TIER2_TITLES:
        _fenced(lines, title, tier2.get(key) or [])
    _render_health_commands(lines, tier2.get("health_commands") or [])

    tier3 = evidence.get("tier3") or {}
    for key, title in _TIER3_TITLES:
        digest = tier3.get(key) or {}
        preview = digest.get("preview") or []
        if preview:
            _fenced(lines, f"{title} ({digest.get('count', 0)} lines)", preview)

    omissions = evidence.get("omissions") or []
    if omissions:
        lines.append("### Omissions")
        lines.extend(f"- {item}" for item in omissions)
        lines.append("")


def render_cluster_report(entry: dict, members: list[dict], app_level: dict | None = None) -> str:
    """Render the one cluster report for an aggregate entry, secrets redacted."""
    incident_id = (entry.get("incident") or {}).get("id", "")
    app = entry.get("app", "")
    lines = [
        "# Cluster Incident Report",
        f"- incident: {incident_id}",
        f"- application: {app}",
        f"- mode: {entry.get('mode', '')}",
        f"- leader: {entry.get('leader', '')}",
        f"- members: {len(members)}",
        f"- generated: {utc_now_iso()}",
        "",
        "## Members",
    ]
    for member in members:
        stale = " **[stale]**" if member.get("stale") else ""
        lines.append(
            f"- {member.get('monitored_unit', '')} (via {member.get('jaime_unit', '')}): "
            f"{member.get('workload', '')}{stale}"
        )
        lines.append(f"  - first-seen: {member.get('first_seen', '')}")
        if member.get("status_message"):
            lines.append(f"  - status-message: {member.get('status_message')}")
        lines.append(f"  - incident: {member.get('per_unit_incident_id', '')}")
        if member.get("stale"):
            lines.append(f"  - last published: {member.get('last_published', '')}")
    lines.append("")

    for member in members:
        _render_evidence(lines, member)

    app_sections = render_app_level_sections(app_level or {})
    if app_sections:
        lines.append("# Application-level evidence")
        lines.append("")
        lines.extend(app_sections)

    return redact_text("\n".join(lines))
