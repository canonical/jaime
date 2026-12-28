"""Unit tests for the aggregate module (Phase 7, spec sections 3-4)."""

import datetime

from jaime.aggregate import (
    MODE_CLUSTER,
    MODE_SINGLE,
    build_members,
    entry_new,
    member_map,
    mode_for,
    render_cluster_report,
)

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
