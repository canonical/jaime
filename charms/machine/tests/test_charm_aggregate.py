"""Unit tests for cluster aggregation, leader-owned calls and action hooks (Phase 7)."""

import json
import unittest.mock as mock

import pytest
from charm import JaimeCharm
from ops.testing import ActionFailed, Harness

from jaime.incident import Suggestion, UsageMetadata
from jaime.principal import StatusTracker
from jaime.timeutil import utc_now_iso

_DEFAULT_CONFIG = {
    "watch-statuses": "error,blocked",
    "failure-timeout-minutes": 5,
    "cooldown-minutes": 30,
}


def make_harness(tmp_path, peers=(), leader=False):
    cfg = {
        **_DEFAULT_CONFIG,
        "report-dir": str(tmp_path / "reports"),
        "audit-log-path": str(tmp_path / "events.jsonl"),
    }
    with mock.patch.object(JaimeCharm, "_ensure_diagnostics"):
        h = Harness(JaimeCharm)
        h.update_config(cfg)
        h.add_relation("principal", "postgresql")
        rel_id = h.add_relation("cluster", "jaime")
        for peer in peers:
            h.add_relation_unit(rel_id, peer)
        h.begin()
        if leader:
            h.set_leader(True)
    h.charm._status_tracker = StatusTracker(state_path=str(tmp_path / "state.json"))
    return h, rel_id


def seed_incident(h, unit="postgresql/0", incident_id="a"):
    h.charm._status_tracker._state = {
        unit: {
            "status": "error",
            "since": "2026-12-18T11:00:00+00:00",
            "unhealthy_since": "2026-12-18T11:00:00+00:00",
            "message": "",
            "incident": {"id": incident_id, "opened_at": "2026-12-18T11:00:00+00:00"},
        }
    }


def peer_state(unit, incident=None, apps=("postgresql",)):
    state = {
        "version": 1,
        "unit": unit,
        "published_at": utc_now_iso(),
        "monitored_apps": list(apps),
        "open_incidents": {},
    }
    if incident:
        state["open_incidents"]["postgresql"] = incident
    return state


def set_peer(h, rel_id, unit, state):
    h.update_relation_data(rel_id, unit, {"state": json.dumps(state)})


def entries_of(h):
    data = h.charm.model.get_relation("cluster").data[h.charm.app]
    return json.loads(data.get("aggregate") or "{}")


def _suggestion():
    return Suggestion.from_llm("diagnosis", ["do a thing"], usage=UsageMetadata(prompt_tokens=10, total_tokens=12))


class TestAggregation:
    def test_cluster_entry_and_one_call(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1", "jaime/2"], leader=True)
        seed_incident(h, "postgresql/0", "a")
        set_peer(
            h,
            rel,
            "jaime/1",
            peer_state(
                "jaime/1",
                {
                    "incident_id": "b",
                    "unit": "postgresql/1",
                    "workload": "error",
                    "status_message": "",
                    "first_seen": "",
                    "status_since": "",
                },
            ),
        )
        set_peer(h, rel, "jaime/2", peer_state("jaime/2"))
        h.charm._publish_cluster_state()

        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()) as run:
            h.charm._aggregate()
            h.charm._aggregate()  # second cycle: no new call

        assert run.call_count == 1
        entry = entries_of(h)["postgresql"]
        assert entry["mode"] == "cluster"
        assert set(entry["members"]) == {"jaime/0", "jaime/1"}
        assert entry["reported"] is True
        assert entry["incident"]["turns"]

    def test_single_mode_for_one_member(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        seed_incident(h, "postgresql/0", "a")
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()

        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h.charm._aggregate()

        entry = entries_of(h)["postgresql"]
        assert entry["mode"] == "single"
        assert entry["members"] == {"jaime/0": "a"}

    def test_single_unit_application_not_aggregated(self, tmp_path):
        h, _rel = make_harness(tmp_path, peers=[], leader=True)
        seed_incident(h, "postgresql/0", "a")
        h.charm._publish_cluster_state()

        with mock.patch.object(JaimeCharm, "_run_mode_logic") as run:
            h.charm._aggregate()

        assert run.call_count == 0
        assert entries_of(h) == {}

    def test_follower_does_not_aggregate(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=False)
        seed_incident(h, "postgresql/0", "a")
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()

        with mock.patch.object(JaimeCharm, "_run_mode_logic") as run:
            h.charm._aggregate()

        assert run.call_count == 0
        assert entries_of(h) == {}

    def test_entry_closes_when_recovered(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        seed_incident(h, "postgresql/0", "a")
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h.charm._aggregate()
        assert entries_of(h)["postgresql"]["closed_at"] is None

        # Everything recovers.
        h.charm._status_tracker._state = {}
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        h.charm._aggregate()
        assert entries_of(h)["postgresql"]["closed_at"] is not None

    def test_leader_change_continues_the_same_entry(self, tmp_path):
        """A new leader reuses the entry (same id) and makes no second call."""
        h1, rel1 = make_harness(tmp_path / "one", peers=["jaime/1"], leader=True)
        seed_incident(h1, "postgresql/0", "a")
        set_peer(h1, rel1, "jaime/1", peer_state("jaime/1"))
        h1.charm._publish_cluster_state()
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h1.charm._aggregate()
        entries = entries_of(h1)
        original_id = entries["postgresql"]["incident"]["id"]

        # A new leader inherits the application databag and continues the entry.
        h2, rel2 = make_harness(tmp_path / "two", peers=["jaime/1"], leader=True)
        seed_incident(h2, "postgresql/0", "a")
        set_peer(h2, rel2, "jaime/1", peer_state("jaime/1"))
        h2.update_relation_data(rel2, "jaime", {"aggregate": json.dumps(entries)})
        h2.charm._publish_cluster_state()
        with mock.patch.object(JaimeCharm, "_run_mode_logic") as run:
            h2.charm._aggregate()

        assert run.call_count == 0
        assert entries_of(h2)["postgresql"]["incident"]["id"] == original_id


class TestActionHooks:
    def test_auto_suggest_disabled_for_multi_unit(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        assert h.charm._auto_suggest_enabled("postgresql/0") is False

    def test_auto_suggest_enabled_single_unit(self, tmp_path):
        h, _rel = make_harness(tmp_path, peers=[], leader=True)
        assert h.charm._auto_suggest_enabled("postgresql/0") is True

    def test_leader_redirect_names_leader(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=False)
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.update_relation_data(rel, "jaime", {"leader": "jaime/1"})
        incident = {"id": "abcdef123456"}
        assert h.charm._leader_redirect("postgresql/0", incident) == "jaime/1"
        message = h.charm._per_unit_redirect("ask", "answer", "postgresql/0", incident, 'question="why"')
        assert "jaime/1" in message
        assert "juju run jaime/1 ask" in message

    def test_leader_serves_when_it_is_the_leader(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        assert h.charm._leader_redirect("postgresql/0", {"id": "x"}) is None

    def test_leader_redirect_fallback_when_unpublished(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=False)
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        assert h.charm._leader_redirect("postgresql/0", {"id": "x"}) == ""
        message = h.charm._per_unit_redirect("ask", "answer", "postgresql/0", {"id": "x"})
        assert "has not published yet" in message

    def test_aggregate_views_leader_only(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        seed_incident(h, "postgresql/0", "a")
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h.charm._aggregate()

        records = h.charm._aggregate_status_records()
        assert records and records[0]["cluster"] is True
        incident_id = records[0]["incident-id"]
        assert h.charm._aggregate_turns(incident_id)
        assert h.charm._aggregate_all_usage()

        follower, _rel2 = make_harness(tmp_path / "f", peers=["jaime/1"], leader=False)
        follower.update_relation_data(1, "jaime", {"aggregate": json.dumps(entries_of(h))})
        assert follower.charm._aggregate_status_records() == []
        assert follower.charm._aggregate_turns(incident_id) is None


class TestAggregateActionTargeting:
    """The leader's no-id ask/get-suggestion/list-suggestions use the aggregate entry."""

    def _leader_with_aggregate(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        seed_incident(h, "postgresql/0", "a")
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h.charm._aggregate()
        return h, entries_of(h)["postgresql"]["incident"]["id"]

    def test_ask_without_id_targets_aggregate(self, tmp_path):
        h, aggregate_id = self._leader_with_aggregate(tmp_path)
        h.update_config({"mode": "suggest"})
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            out = h.run_action("ask", params={"question": "why"})
        assert out.results["incident-id"] == aggregate_id

    def test_get_suggestion_without_id_targets_aggregate(self, tmp_path):
        h, aggregate_id = self._leader_with_aggregate(tmp_path)
        h.update_config({"mode": "suggest"})
        out = h.run_action("get-suggestion")
        assert out.results["incident-id"] == aggregate_id

    def test_list_suggestions_without_id_includes_aggregate(self, tmp_path):
        h, _aggregate_id = self._leader_with_aggregate(tmp_path)
        out = h.run_action("list-suggestions")
        records = json.loads(out.results["result"])
        assert any(record["unit"] == "cluster" for record in records)

    def test_ask_with_per_unit_id_still_targets_the_unit(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        seed_incident(h, "postgresql/0", "unit-xyz")
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        report_dir = tmp_path / "reports"
        report_dir.mkdir(exist_ok=True)
        (report_dir / "unit-xyz.md").write_text("report body")
        h.update_config({"mode": "suggest"})
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            out = h.run_action("ask", params={"question": "why", "incident-id": "unit-xyz"})
        assert out.results["incident-id"] == "unit-xyz"


class TestActions:
    def test_show_status_includes_aggregate_on_leader(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        seed_incident(h, "postgresql/0", "a")
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h.charm._aggregate()

        records = json.loads(h.run_action("show-status").results["result"])
        assert any(record.get("cluster") for record in records)

    def test_ask_on_follower_fails(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=False)
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.update_relation_data(rel, "jaime", {"leader": "jaime/1"})
        seed_incident(h, "postgresql/0", "a")
        h.update_config({"mode": "suggest"})
        with pytest.raises(ActionFailed):
            h.run_action("ask", params={"question": "why"})

    def test_get_suggestion_on_follower_fails(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=False)
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.update_relation_data(rel, "jaime", {"leader": "jaime/1"})
        seed_incident(h, "postgresql/0", "a")
        h.update_config({"mode": "suggest"})
        with pytest.raises(ActionFailed):
            h.run_action("get-suggestion")
