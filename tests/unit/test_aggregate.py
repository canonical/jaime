"""Unit tests for the aggregate module (Phase 7, spec sections 3-4)."""

import datetime

from jaime.aggregate import (
    CALL_STATE_DONE,
    CALL_STATE_IN_PROGRESS,
    CALL_STATE_PENDING,
    MODE_CLUSTER,
    MODE_SINGLE,
    bound_entry,
    build_members,
    call_is_due,
    entry_new,
    member_map,
    members_fingerprint,
    mode_for,
    render_cluster_report,
)
from jaime.cluster import serialize

_NOW = datetime.datetime(2026, 12, 18, 12, 0, 0, tzinfo=datetime.timezone.utc)


def _state(unit, incident=None, published=None, apps=None):
    return {
        "version": 1,
        "unit": unit,
        "published_at": (published or _NOW).isoformat(),
        "monitored_apps": apps if apps is not None else ["postgresql"],
        "open_incidents": {"postgresql": incident} if incident else {},
    }


def _incident(unit="postgresql/0", incident_id="inc-1"):
    return {
        "incident_id": incident_id,
        "unit": unit,
        "workload": "error",
        "status_message": "",
        "first_seen": "2026-12-18T11:00:00+00:00",
        "status_since": "2026-12-18T11:00:00+00:00",
    }


class TestMode:
    def test_single(self):
        assert mode_for(1) == MODE_SINGLE

    def test_cluster(self):
        assert mode_for(2) == MODE_CLUSTER
        assert mode_for(3) == MODE_CLUSTER


class TestEntry:
    def test_entry_new(self):
        members = [{"jaime_unit": "jaime/0", "per_unit_incident_id": "inc-1"}]
        entry = entry_new("postgresql", "jaime/0", members, "2026-12-18T12:00:00+00:00")
        assert entry["app"] == "postgresql"
        assert entry["mode"] == MODE_SINGLE
        assert entry["members"] == {"jaime/0": "inc-1"}
        assert entry["closed_at"] is None
        assert entry["reported"] is False
        assert entry["incident"]["id"]

    def test_member_map(self):
        members = [
            {"jaime_unit": "jaime/0", "per_unit_incident_id": "a"},
            {"jaime_unit": "jaime/1", "per_unit_incident_id": "b"},
        ]
        assert member_map(members) == {"jaime/0": "a", "jaime/1": "b"}


class TestBoundEntry:
    def _entry_with_turns(self, count, size):
        turns = [{"id": i, "question": "", "description": "x" * size, "commands": ["do a thing"]} for i in range(count)]
        return {
            "app": "postgresql",
            "mode": MODE_SINGLE,
            "leader": "jaime/0",
            "members": {"jaime/0": "a"},
            "incident": {"id": "agg", "opened_at": "x", "turns": turns},
            "members_hash": "h",
        }

    def test_small_entry_unchanged(self):
        entry = entry_new("postgresql", "jaime/0", [{"jaime_unit": "jaime/0", "per_unit_incident_id": "a"}])
        assert bound_entry(entry) is entry

    def test_large_conversation_trimmed_to_budget(self):
        entry = self._entry_with_turns(20, 1500)
        bounded = bound_entry(entry, budget=4096)
        assert len(serialize(bounded).encode("utf-8")) <= 4096
        # The newest turn (what ask/list-suggestions read) is kept.
        assert bounded["incident"]["turns"][-1] == entry["incident"]["turns"][-1]
        assert len(bounded["incident"]["turns"]) < 20

    def test_single_huge_turn_truncated(self):
        entry = self._entry_with_turns(1, 50000)
        bounded = bound_entry(entry, budget=4096)
        assert len(serialize(bounded).encode("utf-8")) <= 4096

    def test_many_long_commands_still_bounded(self):
        entry = self._entry_with_turns(1, 10)
        entry["incident"]["turns"][0]["commands"] = ["c" * 3000 for _ in range(1000)]
        bounded = bound_entry(entry, budget=4096)
        assert len(serialize(bounded).encode("utf-8")) <= 4096

    def test_deterministic(self):
        entry = self._entry_with_turns(20, 1500)
        assert bound_entry(entry, budget=4096) == bound_entry(entry, budget=4096)


class TestBuildMembers:
    def test_members_from_states(self):
        states = {
            "jaime/0": _state("jaime/0", _incident("postgresql/0", "a")),
            "jaime/1": _state("jaime/1", _incident("postgresql/1", "b")),
            "jaime/2": _state("jaime/2"),
        }
        evidences = {("jaime/0", "postgresql"): {"tier1": {}}}
        members = build_members("postgresql", states, evidences, 5, _NOW)
        assert [m["jaime_unit"] for m in members] == ["jaime/0", "jaime/1"]
        assert members[0]["per_unit_incident_id"] == "a"
        assert members[0]["evidence"] == {"tier1": {}}
        assert members[0]["stale"] is False

    def test_stale_when_not_published(self):
        old = _NOW - datetime.timedelta(minutes=11)
        states = {"jaime/0": _state("jaime/0", _incident(), published=old)}
        members = build_members("postgresql", states, {}, 5, _NOW)
        assert members[0]["stale"] is True


class TestRenderClusterReport:
    def _members(self, stale=False):
        return [
            {
                "jaime_unit": "jaime/0",
                "monitored_unit": "postgresql/0",
                "workload": "error",
                "status_message": "down",
                "first_seen": "2026-12-18T11:00:00+00:00",
                "status_since": "2026-12-18T11:00:00+00:00",
                "per_unit_incident_id": "a",
                "last_published": _NOW.isoformat(),
                "stale": stale,
                "evidence": {
                    "tier1": {"errors": ["ERROR boom"]},
                    "tier2": {},
                    "tier3": {},
                    "omissions": [],
                },
            }
        ]

    def test_contains_members_and_mode(self):
        members = self._members()
        entry = entry_new("postgresql", "jaime/1", members, "2026-12-18T12:00:00+00:00")
        report = render_cluster_report(entry, members, {})
        assert "Cluster Incident Report" in report
        assert "postgresql" in report
        assert "postgresql/0" in report
        assert "ERROR boom" in report

    def test_stale_marker(self):
        members = self._members(stale=True)
        entry = entry_new("postgresql", "jaime/1", members)
        report = render_cluster_report(entry, members, {})
        assert "[stale]" in report

    def test_failed_snap_logs_rendered(self):
        members = self._members()
        members[0]["evidence"]["tier1"]["failed_snap_logs"] = {"nova.api": ["ERROR snap service crashed"]}
        entry = entry_new("postgresql", "jaime/1", members)
        report = render_cluster_report(entry, members, {})
        assert "Snap logs: nova.api" in report
        assert "ERROR snap service crashed" in report

    def test_app_level_sections(self):
        entry = entry_new("postgresql", "jaime/1", [])
        app_level = {
            "charm_config": {"config_yaml": "options:\n  port:\n    type: int\n    default: 1\n"},
            "juju_config": {"port": {"value": 2, "default": 1, "source": "user", "type": "int"}},
        }
        report = render_cluster_report(entry, [], app_level)
        assert "Application-level evidence" in report
        assert "port" in report


class TestCallLifecycle:
    def _entry(self, **overrides):
        entry = entry_new("postgresql", "jaime/0", [{"jaime_unit": "jaime/0", "per_unit_incident_id": "a"}])
        entry.update(overrides)
        return entry

    def test_new_entry_is_pending_and_due(self):
        entry = self._entry()
        assert entry["call_state"] == CALL_STATE_PENDING
        assert call_is_due(entry) is True

    def test_done_entry_not_due(self):
        assert call_is_due(self._entry(call_state=CALL_STATE_DONE)) is False

    def test_in_progress_never_auto_retried(self):
        # An in_progress claim observed on a later cycle may already have
        # completed its call; it is not auto-retried however old the claim is
        # (Decision 9) — only an explicit ``reset`` recovers it.
        entry = self._entry(call_state=CALL_STATE_IN_PROGRESS, call_claimed_at=_NOW.isoformat())
        assert call_is_due(entry) is False
        much_later = _NOW + datetime.timedelta(days=1)
        stale_entry = self._entry(call_state=CALL_STATE_IN_PROGRESS, call_claimed_at=much_later.isoformat())
        assert call_is_due(stale_entry) is False

    def test_closed_entry_never_due(self):
        assert call_is_due(self._entry(closed_at=_NOW.isoformat())) is False

    def test_legacy_entry_uses_reported_flag(self):
        # Entries written before call_state existed: reported means attempted.
        assert call_is_due({"reported": True}) is False
        assert call_is_due({"reported": False}) is True

    def test_fingerprint_changes_with_evidence_and_stale(self):
        base = [{"jaime_unit": "jaime/0", "per_unit_incident_id": "a", "evidence": {"hash": "h1"}, "stale": False}]
        assert members_fingerprint(base) == members_fingerprint([dict(base[0])])
        assert members_fingerprint(base) != members_fingerprint([{**base[0], "evidence": {"hash": "h2"}}])
        assert members_fingerprint(base) != members_fingerprint([{**base[0], "stale": True}])
