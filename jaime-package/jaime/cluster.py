"""Bounded, unit-specific payload published to the peer relation.

Phase 7 (``specs/261030-feature-clustered-operation/``) has each Jaime unit
publish two things to its side of the ``cluster`` peer relation:

- ``state`` — a tiny JSON blob written every monitoring cycle: this unit's
  identity and the unit-specific incident state for each monitored application.
- ``evidence:<app>`` — a bounded, structured projection of this unit's incident
  context for one monitored application, written only while the incident is
  open and only when its content changed (hash-gated), and removed once the
  incident closes.

The evidence is a *projection*, not the report: application-level evidence
(charm config, available actions, charm links, charm metadata, live Juju config)
is deliberately excluded because it is identical for every peer watching the
application and the leader already has it from its own collection (Decision 6
in ``design.md``). The full Markdown report stays on each unit's disk and is
never published.

Every section is bounded. Degradation is deterministic and never fails: when
the payload exceeds the budget it drops Tier 3, then Tier 2 sections one at a
time, then caps Tier 1, naming every cut in ``omissions``. Secrets are scrubbed
before serialization, using the same rule as the report.

This module is pure: it has no dependency on Juju or ``ops``.
"""

import hashlib
import json
import logging

from jaime.logutils import deduplicate_lines
from jaime.redact import redact_text
from jaime.report import compact_log_lines, digest_network_ports
from jaime.timeutil import parse_ts, utc_now

logger = logging.getLogger(__name__)

# Schema version of the published payloads; bump on an incompatible change.
PAYLOAD_VERSION = 1

# Bound on one ``evidence:<app>`` blob. Deliberately small (compactness, and it
# is multiplied by the number of peers into the leader's aggregate prompt), and
# far below the ~64 KiB per-value databag limit.
PAYLOAD_BUDGET_BYTES = 12 * 1024

# Hard sanity ceiling a bound payload must not exceed. Below the ~64 KiB
# per-value limit; a payload that reaches this would be a bug, not a secret.
MAX_PAYLOAD_BYTES = 48 * 1024

# A peer is stale once it has not published for this multiple of its own
# ``failure-timeout-minutes`` (Decision 3).
STALE_FACTOR = 2

_CAP_T1_ERRORS = 40
_CAP_T1_JOURNAL = 20
_CAP_T1_SYSTEMD = 20
_CAP_T1_SNAP_LOGS = 10
_CAP_T2 = 25
_CAP_T2_LOGFILE_LINES = 10
_CAP_T3_PREVIEW = 5

# Last-resort per-line cap applied when Tier 1's line counts still exceed the
# budget (a few very long lines survive every count-based cut).
_LINE_CAP = 512

# Deterministic drop order for Tier 2 sections when the budget is exceeded.
_TIER2_ORDER = (
    "processes",
    "network_ports",
    "log_files",
    "env_variables",
    "snap_packages",
    "snap_services",
    "health_commands",
)


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------


def _json(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def redact_tree(obj):
    """Return a copy of ``obj`` with every string leaf passed through redaction.

    A list of strings is redacted as one newline-joined block and split back,
    so a secret that spans several lines (a PEM private key, or a log line a
    collector already split on newlines) is caught by the multiline patterns
    instead of slipping through one line at a time. Redacting the serialized
    JSON instead would match across the separators between list elements and
    corrupt the structure, so the block redaction is done here, per list.
    """
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, dict):
        return {key: redact_tree(value) for key, value in obj.items()}
    if isinstance(obj, list):
        if obj and all(isinstance(item, str) for item in obj):
            return redact_text("\n".join(obj)).split("\n")
        return [redact_tree(value) for value in obj]
    return obj


def serialize(obj) -> str:
    """Serialize a payload to a JSON string, redacting its text first."""
    return _json(redact_tree(obj))


def deserialize(text) -> dict:
    """Parse a databag JSON value; ``{}`` when it is missing or malformed."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def payload_hash(obj: dict) -> str:
    """SHA-256 of a payload, excluding its own ``hash`` field.

    Canonical (sorted keys, no spaces, redacted) so an unchanged projection
    hashes the same across cycles and hooks, which is what gates the rewrite.
    """
    body = {key: value for key, value in obj.items() if key != "hash"}
    return hashlib.sha256(_json(redact_tree(body)).encode("utf-8")).hexdigest()


def _size(obj) -> int:
    return len(_json(obj).encode("utf-8"))


def _final_size(ev: dict) -> int:
    """Serialized size of the payload as returned, ``truncated``/``hash`` included.

    ``hash`` is a fixed 64-character hex string, so a placeholder measures the
    final shape before the real hash is computed.
    """
    return _size({**ev, "truncated": bool(ev.get("omissions")), "hash": "0" * 64})


def _truncate_line(line: str, cap: int) -> str:
    return line if len(line) <= cap else line[:cap] + " …[truncated]"


# ---------------------------------------------------------------------------
# State payload
# ---------------------------------------------------------------------------


def incident_state(unit_name: str, entry: dict) -> dict:
    """Unit-specific incident state extracted from a tracker entry."""
    incident = entry.get("incident") or {}
    return {
        "incident_id": incident.get("id", ""),
        "unit": unit_name,
        "workload": entry.get("status", ""),
        "status_message": entry.get("message", ""),
        "first_seen": entry.get("unhealthy_since") or entry.get("since", ""),
        "status_since": entry.get("since", ""),
    }


def build_state(unit_name: str, monitored_apps, open_incidents: dict, published_at: str) -> dict:
    """The small per-unit state published every cycle."""
    return {
        "version": PAYLOAD_VERSION,
        "unit": unit_name,
        "published_at": published_at,
        "monitored_apps": sorted(monitored_apps),
        "open_incidents": open_incidents,
    }


def is_stale(last_published, failure_timeout_minutes: int, now=None, factor: int = STALE_FACTOR) -> bool:
    """Whether a peer's last publication is older than ``factor`` timeouts.

    An unknown or unparsable timestamp is treated as stale.
    """
    ts = parse_ts(last_published)
    if ts is None:
        return True
    now = now or utc_now()
    return (now - ts).total_seconds() > factor * max(0, failure_timeout_minutes) * 60


# ---------------------------------------------------------------------------
# Evidence payload
# ---------------------------------------------------------------------------


def _cap(items, limit: int, marker: str = "", omissions: list | None = None) -> list:
    """Take the first ``limit`` items, recording an omission when any are dropped.

    ``marker`` and ``omissions`` are optional so a caller whose loss is already
    disclosed (a Tier 3 digest carries its own line ``count``) can cap without an
    extra marker. A section cap that would silently discard lines must pass them,
    so the dropped lines are visible even when the payload still fits the budget.
    """
    items = list(items or [])
    if len(items) > limit and marker and omissions is not None:
        omissions.append(f"{marker}->{limit}")
    return items[:limit]


def _cap_tail(items, limit: int, marker: str, omissions: list) -> list:
    """Keep the last ``limit`` items (the most recent lines), recording the loss."""
    items = list(items or [])
    if len(items) > limit:
        omissions.append(f"{marker}->{limit}")
    return items[-limit:]


def _redact_lines(lines) -> list:
    """Redact a complete line list as one block, before it is filtered or capped.

    Redacting only after capping can sever a multiline secret's BEGIN/END marker,
    leaving the remainder unrecognisable and published unredacted. Joining the
    full list first keeps the block intact; the split-back preserves line count.
    """
    lines = list(lines or [])
    if not lines:
        return []
    return redact_text("\n".join(lines)).split("\n")


def _plan_section(context: dict, key: str):
    return (context.get("plan_results") or {}).get(key)


def _errors(context: dict, omissions: list) -> list:
    lines = _redact_lines(context.get("unit_logs") or [])
    matches = [line for line in lines if "ERROR" in line.upper() or "WARNING" in line.upper()]
    # De-duplicate structural repeats, then collapse a burst of identical
    # messages to a single ``×N`` timeline entry.
    return _cap_tail(compact_log_lines(deduplicate_lines(matches)), _CAP_T1_ERRORS, "tier1.errors", omissions)


def _journal(context: dict, omissions: list) -> list:
    return _cap_tail(
        compact_log_lines(_redact_lines(context.get("journal") or [])), _CAP_T1_JOURNAL, "tier1.journal", omissions
    )


def _failed_systemd(context: dict, omissions: list) -> list:
    detail = context.get("systemd_failed_detail") or []
    if detail:
        out = []
        for item in _cap(detail, _CAP_T1_SYSTEMD, "tier1.failed_systemd", omissions):
            extra = []
            if item.get("substate"):
                extra.append(str(item["substate"]))
            if item.get("restarts") not in (None, "", "0"):
                extra.append(f"restarts={item['restarts']}")
            if item.get("exec_main_status") not in (None, "", "0"):
                extra.append(f"exec={item['exec_main_status']}")
            suffix = f" ({', '.join(extra)})" if extra else ""
            out.append(f"{item.get('unit', '')} -> {item.get('status', '')}{suffix}")
        return out
    return _cap(context.get("systemd_failed") or [], _CAP_T1_SYSTEMD, "tier1.failed_systemd", omissions)


def _failed_snap(context: dict, omissions: list) -> tuple[list, dict]:
    snap = context.get("snap") or {}
    services = _cap(snap.get("failed_services") or [], _CAP_T1_SYSTEMD, "tier1.failed_snap_services", omissions)
    logs = {}
    for service, lines in _cap(
        sorted((snap.get("logs") or {}).items()), _CAP_T1_SNAP_LOGS, "tier1.failed_snap_logs", omissions
    ):
        logs[service] = _cap(_redact_lines(lines), _CAP_T1_SNAP_LOGS, "tier1.failed_snap_logs.lines", omissions)
    return services, logs


def _processes(context: dict, omissions: list) -> list:
    section = _plan_section(context, "processes")
    if not section:
        return []
    if section.get("type") == "plan":
        return [
            f"{item.get('name', '')}: {item.get('running_count', 0)} running "
            f"(expected {item.get('expected_min_count', 1)}-{item.get('expected_max_count', 1)})"
            for item in _cap(section.get("items"), _CAP_T2, "tier2.processes", omissions)
        ]
    return _cap(section.get("lines"), _CAP_T2, "tier2.processes", omissions)


def _network_ports(context: dict, omissions: list) -> list:
    section = _plan_section(context, "network_ports")
    if not section:
        return []
    if section.get("type") == "plan":
        return [
            f"{item.get('port', '')}/{item.get('protocol', 'tcp')} -> {item.get('status', '')}"
            for item in _cap(section.get("items"), _CAP_T2, "tier2.network_ports", omissions)
        ]
    return digest_network_ports(_cap(section.get("lines"), _CAP_T2, "tier2.network_ports", omissions))


def _log_files(context: dict, omissions: list) -> list:
    section = _plan_section(context, "log_files")
    if not section:
        return []
    out = []
    for item in _cap(section.get("items"), _CAP_T2, "tier2.log_files", omissions):
        out.append(f"{item.get('path', '')} ({item.get('priority', '')}) -> {item.get('status', '')}")
        # Publish a bounded, redacted excerpt of the file, not just its path and
        # availability: a fault recorded only inside the file would otherwise be
        # invisible to the leader even when the evidence budget has room.
        excerpt = _cap(
            _redact_lines(item.get("lines") or []), _CAP_T2_LOGFILE_LINES, "tier2.log_files.lines", omissions
        )
        out.extend(f"  {line}" for line in excerpt)
    return out


def _env_variables(context: dict, omissions: list) -> list:
    section = _plan_section(context, "env_variables")
    if not section:
        return []
    # Names and set/unset only; the collector never stores values.
    return [
        f"{item.get('name', '')} ({item.get('status', '')})"
        for item in _cap(section.get("items"), _CAP_T2, "tier2.env_variables", omissions)
    ]


def _snap_packages(context: dict, omissions: list) -> list:
    return _cap(context.get("snap_list"), _CAP_T2, "tier2.snap_packages", omissions)


def _snap_services(context: dict, omissions: list) -> list:
    snap = context.get("snap") or {}
    return _cap(snap.get("services"), _CAP_T2, "tier2.snap_services", omissions)


def _health_commands(context: dict, omissions: list) -> list:
    section = _plan_section(context, "health_commands")
    if not section:
        return []
    out = []
    for item in _cap(section.get("items"), _CAP_T2, "tier2.health_commands", omissions):
        out.append(
            {
                "command": item.get("command", ""),
                "returncode": item.get("returncode", 0),
                "stdout": _cap(
                    _redact_lines((item.get("stdout") or "").splitlines()),
                    _CAP_T3_PREVIEW,
                    "tier2.health_commands.stdout",
                    omissions,
                ),
                "stderr": _cap(
                    _redact_lines((item.get("stderr") or "").splitlines()),
                    _CAP_T3_PREVIEW,
                    "tier2.health_commands.stderr",
                    omissions,
                ),
            }
        )
    return out


def _digest(lines) -> dict:
    # Tier 3 is a digest: its ``count`` already discloses what the preview hides,
    # so capping the preview needs no separate omission marker.
    lines = _redact_lines(lines)
    return {"count": len(lines), "preview": _cap(lines, _CAP_T3_PREVIEW)}


def _firewall(context: dict) -> dict:
    fw = context.get("firewall_rules") or {}
    lines = []
    for key in ("iptables", "ufw", "nftables"):
        lines.extend(fw.get(key) or [])
    lines = _redact_lines(lines)
    return {"count": len(lines), "preview": _cap(lines, _CAP_T3_PREVIEW)}


def build_evidence(unit_name: str, app: str, context: dict) -> dict:
    """Project a collected context into the tiered, unit-specific evidence.

    A per-section cap is a cut like any other: each one that discards lines is
    recorded in ``omissions`` (and so sets ``truncated``) as it happens, not only
    when the total budget forces a cut, so a section cannot silently lose lines
    while the payload still fits.
    """
    context = context or {}
    omissions: list = []
    failed_services, failed_logs = _failed_snap(context, omissions)
    evidence = {
        "version": PAYLOAD_VERSION,
        "unit": unit_name,
        "app": app,
        "tier1": {
            "errors": _errors(context, omissions),
            "journal": _journal(context, omissions),
            "failed_systemd": _failed_systemd(context, omissions),
            "failed_snap_services": failed_services,
            "failed_snap_logs": failed_logs,
        },
        "tier2": {
            "processes": _processes(context, omissions),
            "network_ports": _network_ports(context, omissions),
            "log_files": _log_files(context, omissions),
            "env_variables": _env_variables(context, omissions),
            "snap_packages": _snap_packages(context, omissions),
            "snap_services": _snap_services(context, omissions),
            "health_commands": _health_commands(context, omissions),
        },
        "tier3": {
            "disk": _digest(context.get("disk_usage")),
            "memory": _digest(context.get("memory_summary")),
            "ss_connections": _digest(context.get("ss_connections")),
            "firewall": _firewall(context),
        },
        # Collapse repeated markers (one nested preview cap hit by several items)
        # so the list reads as a summary, not one row per capped item.
        "omissions": list(dict.fromkeys(omissions)),
    }
    return evidence


def _prune(evidence: dict) -> dict:
    """Drop empty sections so the budget is spent on evidence, not scaffolding."""
    for tier in ("tier2", "tier3"):
        if isinstance(evidence.get(tier), dict):
            evidence[tier] = {key: value for key, value in evidence[tier].items() if value}
    if isinstance(evidence.get("tier1"), dict):
        evidence["tier1"] = {key: value for key, value in evidence["tier1"].items() if value}
    evidence.setdefault("omissions", [])
    return evidence


def _enforce_line_budget(ev: dict, omissions: list, budget: int) -> None:
    """Final guarantee: cap line lengths, then drop Tier 1 lists until it fits.

    Capping the number of lines does not bound a payload made of a few very long
    lines, so the longest lists are truncated by characters first, then drained
    field by field. Every cut is named in ``omissions``.
    """
    tier1 = ev.get("tier1", {})
    if _final_size(ev) > budget:
        for field in ("errors", "journal"):
            value = tier1.get(field)
            if isinstance(value, list):
                tier1[field] = [_truncate_line(line, _LINE_CAP) for line in value]
                omissions.append(f"tier1.{field}->{_LINE_CAP}chars")
    for field in ("errors", "journal", "failed_systemd", "failed_snap_services", "failed_snap_logs"):
        if _final_size(ev) <= budget:
            break
        if tier1.get(field):
            tier1[field] = {} if field == "failed_snap_logs" else []
            omissions.append(f"tier1.{field}")


def bound_evidence(evidence: dict, budget: int = PAYLOAD_BUDGET_BYTES) -> dict:
    """Redact then bound ``evidence`` to ``budget``, marking every cut.

    Degradation is deterministic (Tier 3, then Tier 2 section by section, then a
    capped and line-truncated Tier 1) and never raises; the returned payload
    carries a ``hash`` for change-gating. The budget is enforced on the payload
    as it is returned (``truncated`` and ``hash`` included), not on the content
    before those fields are added.
    """
    ev = _prune(redact_tree(evidence))
    omissions = ev.setdefault("omissions", [])

    if _final_size(ev) > budget:
        for name in sorted(ev.get("tier3", {})):
            omissions.append(f"tier3.{name}")
        ev["tier3"] = {}

        for name in _TIER2_ORDER:
            if _final_size(ev) <= budget:
                break
            if name in ev.get("tier2", {}):
                del ev["tier2"][name]
                omissions.append(f"tier2.{name}")

        for cap in (20, 10, 5):
            if _final_size(ev) <= budget:
                break
            for field in ("errors", "journal"):
                value = ev.get("tier1", {}).get(field)
                if isinstance(value, list) and len(value) > cap:
                    ev["tier1"][field] = value[:cap]
                    omissions.append(f"tier1.{field}->{cap}")

        for field in ("failed_snap_logs", "failed_snap_services", "failed_systemd"):
            if _final_size(ev) <= budget:
                break
            if ev.get("tier1", {}).get(field):
                ev["tier1"][field] = {} if field == "failed_snap_logs" else []
                omissions.append(f"tier1.{field}")

        _enforce_line_budget(ev, omissions, budget)

    # Per-section markers (from ``build_evidence``) plus the budget markers above
    # can repeat; collapse them so the payload stays a summary.
    ev["omissions"] = list(dict.fromkeys(omissions))
    ev["truncated"] = bool(ev["omissions"])
    ev["hash"] = payload_hash(ev)
    if _size(ev) > MAX_PAYLOAD_BYTES:  # pragma: no cover - a bug, not a real path
        logger.warning("cluster evidence still exceeds the hard ceiling: %d bytes", _size(ev))
    return ev
