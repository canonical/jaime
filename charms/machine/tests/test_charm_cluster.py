"""Unit tests for cluster peer publication and same-machine dedup (Phase 7, spec section 2)."""

import json
import unittest.mock as mock

from charm import JaimeCharm, co_located_actor
from ops.model import ActiveStatus
from ops.testing import Harness

from jaime.principal import StatusTracker

_DEFAULT_CONFIG = {
    "watch-statuses": "error,blocked",
    "failure-timeout-minutes": 5,
    "cooldown-minutes": 30,
    "watch-applications": "*",
}


def make_harness(tmp_path, config_overrides=None, principal="postgresql", with_cluster=True, peers=()):
    cfg = {**_DEFAULT_CONFIG, **(config_overrides or {})}
    with mock.patch.object(JaimeCharm, "_ensure_diagnostics"):
        h = Harness(JaimeCharm)
        h.update_config(cfg)
        if principal:
            h.add_relation("principal", principal)
        rel_id = None
        if with_cluster:
            rel_id = h.add_relation("cluster", "jaime")
            for peer in peers:
                h.add_relation_unit(rel_id, peer)
        h.begin()
    h.charm._status_tracker = StatusTracker(state_path=str(tmp_path / "state.json"))
    return h, rel_id


def _cluster_data(h):
    relation = h.charm.model.get_relation("cluster")
    return relation.data[h.charm.unit]


class TestCoLocatedActor:
    def test_no_peers_returns_none(self):
        assert co_located_actor("jaime/0", []) is None

    def test_lower_peer_acts(self):
        assert co_located_actor("jaime/1", ["jaime/0"]) == "jaime/0"

    def test_self_acts_when_lowest(self):
        assert co_located_actor("jaime/0", ["jaime/1", "jaime/2"]) == "jaime/0"


class TestStatePublication:
    def test_state_published(self, tmp_path):
        h, _ = make_harness(tmp_path)
        h.charm._publish_cluster_state()
        state = json.loads(_cluster_data(h)["state"])
        assert state["unit"] == h.charm.unit.name
        assert state["monitored_apps"] == ["postgresql"]
        assert "published_at" in state

    def test_open_incident_in_state(self, tmp_path):
        h, _ = make_harness(tmp_path)
        h.charm._status_tracker._state = {
            "postgresql/0": {
                "status": "error",
                "since": "2026-12-17T10:00:00+00:00",
                "unhealthy_since": "2026-12-17T09:00:00+00:00",
                "message": "down",
                "incident": {"id": "inc-1", "opened_at": "2026-12-17T10:00:00+00:00"},
            }
        }
        h.charm._publish_cluster_state()
        state = json.loads(_cluster_data(h)["state"])
        assert state["open_incidents"]["postgresql"]["incident_id"] == "inc-1"

    def test_no_relation_is_noop(self, tmp_path):
        h, _ = make_harness(tmp_path, with_cluster=False)
        h.charm._publish_cluster_state()  # must not raise
        assert h.charm._cluster_relation() is None


class TestEvidencePublication:
    def test_evidence_written_for_monitored_app(self, tmp_path):
        h, _ = make_harness(tmp_path)
        h.charm._publish_evidence("postgresql/0", {"unit_logs": ["2026-12-17 10:00:00 ERROR boom"]})
        assert "evidence:postgresql" in _cluster_data(h)

    def test_evidence_not_written_for_unmonitored_app(self, tmp_path):
        h, _ = make_harness(tmp_path)
        h.charm._publish_evidence("redis/0", {"unit_logs": ["2026-12-17 10:00:00 ERROR boom"]})
        assert "evidence:redis" not in _cluster_data(h)

    def test_evidence_hash_gated(self, tmp_path):
        h, _ = make_harness(tmp_path)
        context = {"unit_logs": ["2026-12-17 10:00:00 ERROR boom"]}
        h.charm._publish_evidence("postgresql/0", context)
        stored = json.loads(_cluster_data(h)["evidence:postgresql"])

        # A sentinel carrying the same hash survives a no-op republish and is
        # dropped when the content changes.
        _cluster_data(h)["evidence:postgresql"] = json.dumps({"hash": stored["hash"], "sentinel": True})
        h.charm._publish_evidence("postgresql/0", context)
        assert "sentinel" in _cluster_data(h)["evidence:postgresql"]

        h.charm._publish_evidence("postgresql/0", {"unit_logs": ["2026-12-17 10:00:00 ERROR other"]})
        assert "sentinel" not in _cluster_data(h)["evidence:postgresql"]

    def test_evidence_cleared_when_incident_closed(self, tmp_path):
        h, _ = make_harness(tmp_path)
        h.charm._publish_evidence("postgresql/0", {"unit_logs": ["2026-12-17 10:00:00 ERROR boom"]})
        assert "evidence:postgresql" in _cluster_data(h)
        # No open incident in the tracker, so the next state pass clears it.
        h.charm._publish_cluster_state()
        assert "evidence:postgresql" not in _cluster_data(h)

    def test_write_incident_report_publishes(self, tmp_path):
        h, _ = make_harness(tmp_path)
        with (
            mock.patch.object(JaimeCharm, "_collect_context", return_value={"unit_logs": ["ERROR x"]}),
            mock.patch("jaime.core.generate_report", return_value="/tmp/report.md"),
        ):
            h.charm._write_incident_report("postgresql/0", "error", "2026-12-17T10:00:00+00:00", "", "inc-1", False)
        assert "evidence:postgresql" in _cluster_data(h)

    def test_write_incident_report_survives_publish_failure(self, tmp_path):
        h, _ = make_harness(tmp_path)
        with (
            mock.patch.object(JaimeCharm, "_collect_context", return_value={}),
            mock.patch("jaime.core.generate_report", return_value="/tmp/report.md"),
            mock.patch.object(JaimeCharm, "_publish_evidence", side_effect=RuntimeError("boom")),
        ):
            _context, path = h.charm._write_incident_report(
                "postgresql/0", "error", "2026-12-17T10:00:00+00:00", "", "inc-1", False
            )
        assert path == "/tmp/report.md"


class TestStandDown:
    def test_stand_down_status_message(self, tmp_path):
        h, _ = make_harness(tmp_path)
        h.charm.unit.status = ActiveStatus("Ready: monitoring postgresql")
        h.charm._report_stand_down("jaime/0")
        assert "standing down" in h.charm.unit.status.message
        assert "jaime/0" in h.charm.unit.status.message

    def test_no_stand_down_without_relation(self, tmp_path):
        h, _ = make_harness(tmp_path, with_cluster=False)
        assert h.charm._same_machine_dedup(["jaime/1"], {"redis/0"}) is None

    def test_no_stand_down_when_lowest(self, tmp_path):
        # The Harness local unit is always jaime/0, the lowest possible name, so
        # it acts and never stands down for a higher peer.
        h, _ = make_harness(tmp_path, peers=["jaime/1"])
        assert h.charm._same_machine_dedup(["jaime/1"], {"redis/0"}) is None

    def test_non_peer_colocated_unit_ignored(self, tmp_path):
        h, _ = make_harness(tmp_path, peers=["jaime/1"])
        assert h.charm._same_machine_dedup(["other/9"], {"redis/0"}) is None

    def test_candidate_requires_overlapping_watch(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"])
        h.update_relation_data(rel, "jaime/1", {"state": json.dumps({"monitored_apps": ["redis"]})})
        # Overlapping app: the peer is a candidate.
        assert h.charm._dedup_candidates(["jaime/1"], {"redis/0"}) == ["jaime/1"]
        # A unit of a different application: the peer is not.
        assert h.charm._dedup_candidates(["jaime/1"], {"postgresql/0"}) == []

    def test_candidate_ignores_unpublished_peer(self, tmp_path):
        h, _rel = make_harness(tmp_path, peers=["jaime/1"])
        # No published state: not a confirmed overlap, so not a candidate.
        assert h.charm._dedup_candidates(["jaime/1"], {"redis/0"}) == []

    def test_peer_covered_units_limited_to_its_apps(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"])
        h.update_relation_data(rel, "jaime/1", {"state": json.dumps({"monitored_apps": ["redis"]})})
        assert h.charm._peer_covered_units("jaime/1", {"redis/0", "logrotated/0"}) == {"redis/0"}

    def test_retire_stood_down_closes_and_unpublishes(self, tmp_path):
        h, _ = make_harness(tmp_path)
        h.charm._status_tracker._state = {
            "redis/0": {
                "status": "error",
                "since": "2026-12-17T10:00:00+00:00",
                "unhealthy_since": "2026-12-17T09:00:00+00:00",
                "message": "",
                "incident": {"id": "inc-9", "opened_at": "2026-12-17T10:00:00+00:00"},
            }
        }
        h.charm._retire_stood_down({"redis/0"})
        assert not h.charm._status_tracker.has_open_incident("redis/0")
        h.charm._publish_cluster_state()
        state = json.loads(_cluster_data(h)["state"])
        assert "redis" not in state["open_incidents"]

    def test_retire_stood_down_leaves_others_open(self, tmp_path):
        h, _ = make_harness(tmp_path)
        h.charm._status_tracker._state = {
            "postgresql/0": {
                "status": "error",
                "since": "2026-12-17T10:00:00+00:00",
                "unhealthy_since": "2026-12-17T09:00:00+00:00",
                "message": "",
                "incident": {"id": "inc-1", "opened_at": "2026-12-17T10:00:00+00:00"},
            }
        }
        h.charm._retire_stood_down({"redis/0"})
        assert h.charm._status_tracker.has_open_incident("postgresql/0")
