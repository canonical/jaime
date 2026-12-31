"""Unit tests for cluster aggregation, leader-owned calls and action hooks (Phase 7)."""

import json
import unittest.mock as mock

import pytest
from charm import JaimeCharm
from ops.model import ActiveStatus, BlockedStatus
from ops.testing import ActionFailed, Harness

from jaime.incident import Incident, Suggestion, UsageMetadata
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

    def test_new_leader_takes_ownership_and_rebuilds_report(self, tmp_path):
        """An inherited entry naming the old leader is adopted; its report is rebuilt."""
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        seed_incident(h, "postgresql/0", "a")
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        stale = {
            "postgresql": {
                "app": "postgresql",
                "mode": "cluster",
                "leader": "jaime/9",
                "members": {"jaime/0": "a"},
                "incident": {"id": "agg-1", "opened_at": "x"},
                "report_file": "agg-1.md",
                "closed_at": None,
                "reported": True,
            }
        }
        h.update_relation_data(rel, "jaime", {"aggregate": json.dumps(stale)})

        with mock.patch.object(JaimeCharm, "_run_mode_logic") as run:
            h.charm._aggregate()

        entry = entries_of(h)["postgresql"]
        assert entry["leader"] == "jaime/0"
        assert entry["incident"]["id"] == "agg-1"
        assert run.call_count == 0
        assert (tmp_path / "reports" / "agg-1.md").exists()


class TestActionHooks:
    def test_auto_suggest_disabled_for_multi_unit(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        assert h.charm._auto_suggest_enabled("postgresql/0") is False

    def test_auto_suggest_enabled_single_unit(self, tmp_path):
        h, _rel = make_harness(tmp_path, peers=[], leader=True)
        assert h.charm._auto_suggest_enabled("postgresql/0") is True

    def test_auto_suggest_deferred_until_peer_publishes(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        # The peer is on the relation but has not published its state yet, so
        # the per-unit automatic call is deferred rather than risking a second
        # call once the peer's membership is known.
        assert h.charm._auto_suggest_enabled("postgresql/0") is False
        set_peer(h, rel, "jaime/1", peer_state("jaime/1", apps=("redis",)))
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

    def test_follower_retry_targets_aggregate_id(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=False)
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        entry = {
            "app": "postgresql",
            "mode": "single",
            "leader": "jaime/1",
            "members": {"jaime/0": "a"},
            "incident": {"id": "agg-uuid-0001", "opened_at": "x"},
            "closed_at": None,
        }
        h.update_relation_data(rel, "jaime", {"leader": "jaime/1", "aggregate": json.dumps({"postgresql": entry})})
        message = h.charm._per_unit_redirect("list-suggestions", "list suggestions", "postgresql/0", {"id": "a"})
        assert "incident-id=agg-uuid-0001" in message
        assert "juju run jaime/1 list-suggestions" in message

    def test_get_suggestion_follower_redirect_targets_aggregate_id(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=False)
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        entry = {
            "app": "postgresql",
            "mode": "single",
            "leader": "jaime/1",
            "members": {"jaime/0": "a"},
            "incident": {"id": "agg-uuid-0001", "opened_at": "x"},
            "closed_at": None,
        }
        h.update_relation_data(rel, "jaime", {"leader": "jaime/1", "aggregate": json.dumps({"postgresql": entry})})
        message = h.charm._per_unit_redirect("get-suggestion", "get a suggestion", "postgresql/0", {"id": "a"})
        assert "incident-id=agg-uuid-0001" in message
        assert "juju run jaime/1 get-suggestion" in message

    def test_leader_redirect_fallback_when_unpublished(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=False)
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        assert h.charm._leader_redirect("postgresql/0", {"id": "x"}) == ""
        message = h.charm._per_unit_redirect("ask", "answer", "postgresql/0", {"id": "x"})
        assert "has not published yet" in message

    def test_leader_redirect_during_watcher_dip_with_open_aggregate(self, tmp_path):
        # The peer (the leader) has stopped watching postgresql, so
        # _app_is_multi_unit alone would say this looks single-unit again. But
        # its aggregate for postgresql is still open, so the episode remains
        # leader-owned and a follower must still redirect for it.
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=False)
        set_peer(h, rel, "jaime/1", peer_state("jaime/1", apps=("redis",)))
        assert h.charm._app_is_multi_unit("postgresql") is False
        entry = {
            "app": "postgresql",
            "mode": "single",
            "leader": "jaime/1",
            "members": {"jaime/0": "a"},
            "incident": {"id": "agg-uuid-0002", "opened_at": "x"},
            "closed_at": None,
        }
        h.update_relation_data(rel, "jaime", {"leader": "jaime/1", "aggregate": json.dumps({"postgresql": entry})})
        assert h.charm._leader_redirect("postgresql/0", {"id": "a"}) == "jaime/1"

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

    def test_list_suggestions_with_per_unit_id_excludes_aggregate(self, tmp_path):
        h, _aggregate_id = self._leader_with_aggregate(tmp_path)
        # Give the per-unit incident a turn so the filter is observable.
        incident = h.charm._status_tracker._state["postgresql/0"]["incident"]
        incident["turns"] = [{"id": 1, "question": "", "description": "unit answer", "generated_at": "x"}]
        out = h.run_action("list-suggestions", params={"incident-id": "a"})
        records = json.loads(out.results["result"])
        assert [record["unit"] for record in records] == ["postgresql/0"]

    def test_aggregate_get_suggestion_regenerates_on_new_context(self, tmp_path):
        h, _aggregate_id = self._leader_with_aggregate(tmp_path)
        h.update_config({"mode": "suggest"})
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()) as run:
            out = h.run_action("get-suggestion", params={"additional-context": "fresh context"})
        assert run.call_count == 1
        assert out.results["cached"] == "false"

    def test_aggregate_get_suggestion_uses_cache_when_report_unchanged(self, tmp_path):
        h, _aggregate_id = self._leader_with_aggregate(tmp_path)
        h.update_config({"mode": "suggest"})
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()) as run:
            out = h.run_action("get-suggestion")
        assert run.call_count == 0
        assert out.results["cached"] == "true"

    def test_aggregate_get_suggestion_regenerates_after_report_change(self, tmp_path):
        # The report file name is stable, so the cache must key on the report's
        # input fingerprint: a refreshed report (members_hash moved) makes the
        # stored one-shot answer stale.
        h, _aggregate_id = self._leader_with_aggregate(tmp_path)
        h.update_config({"mode": "suggest"})
        rel = h.charm.model.get_relation("cluster")
        entries = entries_of(h)
        entries["postgresql"]["members_hash"] = "changed-since-the-answer"
        h.update_relation_data(rel.id, "jaime", {"aggregate": json.dumps(entries)})
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()) as run:
            out = h.run_action("get-suggestion")
        assert run.call_count == 1
        assert out.results["cached"] == "false"

    def test_aggregate_ask_is_audited(self, tmp_path):
        h, aggregate_id = self._leader_with_aggregate(tmp_path)
        h.update_config({"mode": "suggest"})
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h.run_action("ask", params={"question": "why"})
        events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
        audited = [e for e in events if e.get("event") == "suggestion-generated" and e.get("cluster")]
        assert audited[-1]["question"] == "why"
        assert audited[-1]["incident_id"] == aggregate_id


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


class TestAppLevelContext:
    """The cluster report's application-level evidence follows the aggregate app."""

    def test_uses_monitored_app_local_unit(self, tmp_path):
        h, _rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        members = [
            {"jaime_unit": "jaime/0", "monitored_unit": "redis/0"},
            {"jaime_unit": "jaime/1", "monitored_unit": "redis/1"},
        ]
        with mock.patch("charm.collect_charm_config", return_value={"config_yaml": "options: {}"}) as collect:
            context = h.charm._collect_app_level_context("redis", members)
        assert context["charm_config"] == {"config_yaml": "options: {}"}
        assert collect.call_args_list[0].args[0] == "redis/0"

    def test_uses_principal_unit_for_principal_app(self, tmp_path):
        h, _rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        with (
            mock.patch.object(JaimeCharm, "_principal_unit_name", return_value="postgresql/0"),
            mock.patch("charm.collect_charm_config", return_value={"config_yaml": "x"}) as collect,
        ):
            h.charm._collect_app_level_context("postgresql", [])
        assert collect.call_args_list[0].args[0] == "postgresql/0"

    def test_no_local_unit_omits_app_level(self, tmp_path):
        h, _rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        with mock.patch("charm.collect_charm_config", return_value={}):
            context = h.charm._collect_app_level_context(
                "redis", [{"jaime_unit": "jaime/1", "monitored_unit": "redis/1"}]
            )
        assert context == {}


class TestCallClaimAndRecovery:
    """The automatic call is claimed before the provider runs and is not duplicated."""

    def _leader_with_open_entry(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        seed_incident(h, "postgresql/0", "a")
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h.charm._aggregate()
        return h, rel

    def test_claim_persisted_before_provider_call(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        seed_incident(h, "postgresql/0", "a")
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        seen = {}

        def provider(report, *args, **kwargs):
            data = h.charm.model.get_relation("cluster").data[h.charm.app]
            seen["state"] = json.loads(data["aggregate"])["postgresql"]["call_state"]
            return _suggestion()

        with mock.patch.object(JaimeCharm, "_run_mode_logic", side_effect=provider):
            h.charm._aggregate()
        assert seen["state"] == "in_progress"
        assert entries_of(h)["postgresql"]["call_state"] == "done"

    def test_report_write_failure_leaves_call_pending_then_retries(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        seed_incident(h, "postgresql/0", "a")
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        with (
            mock.patch.object(JaimeCharm, "_write_cluster_report", return_value=""),
            mock.patch.object(JaimeCharm, "_run_mode_logic") as run,
        ):
            h.charm._aggregate()
        assert run.call_count == 0
        assert entries_of(h)["postgresql"]["call_state"] == "pending"

        # Disk recovers: the next cycle rewrites the report and makes the call.
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()) as run2:
            h.charm._aggregate()
        assert run2.call_count == 1
        assert entries_of(h)["postgresql"]["call_state"] == "done"

    def test_watcher_dip_keeps_open_entry(self, tmp_path):
        h, rel = self._leader_with_open_entry(tmp_path)
        assert entries_of(h)["postgresql"]["closed_at"] is None
        # The peer stops watching postgresql; the leader's own incident is still
        # open, so the entry must stay open rather than close and reopen.
        set_peer(h, rel, "jaime/1", peer_state("jaime/1", apps=("redis",)))
        h.charm._publish_cluster_state()
        with mock.patch.object(JaimeCharm, "_run_mode_logic") as run:
            h.charm._aggregate()
        assert entries_of(h)["postgresql"]["closed_at"] is None
        assert run.call_count == 0

    def test_absent_recorded_member_counts_as_open(self, tmp_path):
        # A member absent from the published states (it left the relation) is not
        # proof of recovery, so the entry must not close.
        h, _rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        entry = {"app": "postgresql", "members": {"jaime/1": "b"}}
        assert h.charm._entry_members_open(entry, {}) is True

    def test_present_recovered_member_closes(self, tmp_path):
        h, _rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        entry = {"app": "postgresql", "members": {"jaime/1": "b"}}
        states = {"jaime/1": {"open_incidents": {}}}  # present, recovered
        assert h.charm._entry_members_open(entry, states) is False

    def test_departed_member_keeps_entry_open(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        entry = {
            "app": "postgresql",
            "mode": "cluster",
            "leader": "jaime/0",
            "members": {"jaime/1": "b"},
            "incident": {"id": "agg", "opened_at": "x"},
            "closed_at": None,
            "call_state": "done",
            "members_hash": "h",
        }
        h.update_relation_data(rel, "jaime", {"aggregate": json.dumps({"postgresql": entry})})
        h.charm._publish_cluster_state()
        h.charm._aggregate()
        assert entries_of(h)["postgresql"]["closed_at"] is None

    def test_evidence_change_rebuilds_report_without_call(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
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
        h.charm._publish_cluster_state()
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h.charm._aggregate()

        # The peer publishes new evidence for its still-open incident: the report
        # is rebuilt, but no second call is made.
        h.update_relation_data(rel, "jaime/1", {"evidence:postgresql": json.dumps({"hash": "new-hash", "tier1": {}})})
        with (
            mock.patch.object(JaimeCharm, "_write_cluster_report", wraps=h.charm._write_cluster_report) as write,
            mock.patch.object(JaimeCharm, "_run_mode_logic") as run,
        ):
            h.charm._aggregate()
        assert write.call_count == 1
        assert run.call_count == 0

    def test_failed_refresh_write_is_retried_next_cycle(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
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
        h.charm._publish_cluster_state()
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h.charm._aggregate()
        hash_before = entries_of(h)["postgresql"]["members_hash"]

        # The peer's evidence changes (a refresh is due), but the write fails.
        h.update_relation_data(rel, "jaime/1", {"evidence:postgresql": json.dumps({"hash": "new-hash", "tier1": {}})})
        with (
            mock.patch.object(JaimeCharm, "_write_cluster_report", return_value=""),
            mock.patch.object(JaimeCharm, "_run_mode_logic") as run,
        ):
            h.charm._aggregate()
        assert run.call_count == 0
        # members_hash must not advance: a failed write must not be mistaken for
        # a successful one, or the mismatch that triggers the retry is lost.
        assert entries_of(h)["postgresql"]["members_hash"] == hash_before

        # Disk recovers: the next cycle retries the rewrite and advances the hash.
        with (
            mock.patch.object(JaimeCharm, "_write_cluster_report", wraps=h.charm._write_cluster_report) as write,
            mock.patch.object(JaimeCharm, "_run_mode_logic") as run2,
        ):
            h.charm._aggregate()
        assert write.call_count == 1
        assert run2.call_count == 0
        assert entries_of(h)["postgresql"]["members_hash"] != hash_before

    def test_deferred_per_unit_call_resumes_when_single_unit(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        # A peer on the relation with no published state: membership unknown.
        incident = Incident.open().with_report("resume.md").with_pending_auto_suggest(True)
        h.charm._status_tracker._state = {
            "postgresql/0": {
                "status": "error",
                "since": "2026-12-18T11:00:00+00:00",
                "unhealthy_since": "2026-12-18T11:00:00+00:00",
                "message": "",
                "incident": incident.to_dict(),
            }
        }
        report_dir = tmp_path / "reports"
        report_dir.mkdir(exist_ok=True)
        (report_dir / "resume.md").write_text("report body")

        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()) as run:
            h.charm._resume_pending_auto_suggests()
        assert run.call_count == 0  # still unknown: deferred

        set_peer(h, rel, "jaime/1", peer_state("jaime/1", apps=("redis",)))
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()) as run2:
            h.charm._resume_pending_auto_suggests()
        assert run2.call_count == 1
        assert not h.charm._status_tracker.current_incident("postgresql/0").get("pending_auto_suggest")

    def test_deferred_per_unit_call_kept_pending_on_report_read_failure(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        incident = Incident.open().with_report("missing.md").with_pending_auto_suggest(True)
        h.charm._status_tracker._state = {
            "postgresql/0": {
                "status": "error",
                "since": "2026-12-18T11:00:00+00:00",
                "unhealthy_since": "2026-12-18T11:00:00+00:00",
                "message": "",
                "incident": incident.to_dict(),
            }
        }
        set_peer(h, rel, "jaime/1", peer_state("jaime/1", apps=("redis",)))  # membership known: single-unit

        # The report is not on disk yet (a transient read failure): the call
        # must not be attempted, and the pending flag must stay set so a later
        # cycle can retry it once the report exists.
        with mock.patch.object(JaimeCharm, "_run_mode_logic") as run:
            h.charm._resume_pending_auto_suggests()
        assert run.call_count == 0
        assert h.charm._status_tracker.current_incident("postgresql/0").get("pending_auto_suggest") is True

        # The report appears: the deferred call is now made and the flag clears.
        report_dir = tmp_path / "reports"
        report_dir.mkdir(exist_ok=True)
        (report_dir / "missing.md").write_text("report body")
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()) as run2:
            h.charm._resume_pending_auto_suggests()
        assert run2.call_count == 1
        assert not h.charm._status_tracker.current_incident("postgresql/0").get("pending_auto_suggest")

    def test_stuck_in_progress_claim_is_never_auto_retried(self, tmp_path):
        # A crash (or a lost leadership) between the claim save and the "done"
        # save leaves call_state=in_progress. Even much later, this must not be
        # auto-retried: the provider call may already have succeeded.
        h, rel = self._leader_with_open_entry(tmp_path)
        entries = entries_of(h)
        entries["postgresql"]["call_state"] = "in_progress"
        h.update_relation_data(rel, "jaime", {"aggregate": json.dumps(entries)})

        with mock.patch.object(JaimeCharm, "_run_mode_logic") as run:
            h.charm._aggregate()
        assert run.call_count == 0
        assert entries_of(h)["postgresql"]["call_state"] == "in_progress"

        # It is visible, so an operator can notice and recover it.
        records = json.loads(h.run_action("show-status").results["result"])
        [record] = [r for r in records if r.get("cluster")]
        assert record["call-state"] == "in_progress"

        # reset is the explicit recovery: it closes the entry outright.
        h.run_action("reset")
        assert entries_of(h)["postgresql"]["closed_at"] is not None


class TestSharedVisibility:
    def _leader_with_aggregate(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        seed_incident(h, "postgresql/0", "a")
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h.charm._aggregate()
        return h, rel

    def test_reset_closes_aggregate(self, tmp_path):
        h, _rel = self._leader_with_aggregate(tmp_path)
        assert entries_of(h)["postgresql"]["closed_at"] is None

        h.run_action("reset")

        assert entries_of(h)["postgresql"]["closed_at"] is not None
        assert h.charm._aggregate_open() == []
        records = json.loads(h.run_action("show-status").results["result"])
        assert not any(record.get("cluster") for record in records)

    def test_list_incidents_leader_lists_aggregate_once(self, tmp_path):
        h, _rel = self._leader_with_aggregate(tmp_path)
        aggregate_id = entries_of(h)["postgresql"]["incident"]["id"]
        records = json.loads(h.run_action("list-incidents").results["result"])
        matches = [r for r in records if r["incident_id"] == aggregate_id]
        assert len(matches) == 1
        assert matches[0]["cluster"] is True

    def test_list_incidents_follower_omits_aggregate(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=False)
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        entry = {
            "app": "postgresql",
            "mode": "cluster",
            "leader": "jaime/1",
            "members": {},
            "incident": {"id": "agg-x", "opened_at": "x"},
            "closed_at": None,
        }
        h.update_relation_data(rel, "jaime", {"leader": "jaime/1", "aggregate": json.dumps({"postgresql": entry})})
        records = json.loads(h.run_action("list-incidents").results["result"])
        assert records == []

    def test_list_incidents_keeps_overwritten_episode_as_history(self, tmp_path):
        # Entries hold one record per application: once a prior episode closes
        # and a new one opens for the same app, the old entry is overwritten.
        # Its audit rows must still surface the closed episode.
        h, rel = self._leader_with_aggregate(tmp_path)
        first_id = entries_of(h)["postgresql"]["incident"]["id"]

        # The first episode recovers.
        h.charm._status_tracker._state = {}
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        h.charm._aggregate()
        assert entries_of(h)["postgresql"]["closed_at"] is not None

        # A new episode opens for the same application, overwriting the entry.
        seed_incident(h, "postgresql/0", "a2")
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h.charm._aggregate()
        second_id = entries_of(h)["postgresql"]["incident"]["id"]
        assert second_id != first_id

        records = json.loads(h.run_action("list-incidents").results["result"])
        ids = {r["incident_id"] for r in records}
        assert first_id in ids  # historical, read back from the audit log
        assert second_id in ids  # live, from the shared aggregate entry
        [second_record] = [r for r in records if r["incident_id"] == second_id]
        assert second_record["cluster"] is True

        # A follower never sees either, live or historical.
        h.set_leader(False)
        follower_records = json.loads(h.run_action("list-incidents").results["result"])
        assert not any(r["incident_id"] in (first_id, second_id) for r in follower_records)


class TestAggregateAmbiguity:
    def test_get_suggestion_with_incident_id_targets_aggregate(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        seed_incident(h, "postgresql/0", "a")
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h.charm._aggregate()
        aggregate_id = entries_of(h)["postgresql"]["incident"]["id"]
        h.update_config({"mode": "suggest"})
        out = h.run_action("get-suggestion", params={"incident-id": aggregate_id})
        assert out.results["incident-id"] == aggregate_id

    def test_get_suggestion_ambiguous_fails_without_call(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        entries = {
            "postgresql": {
                "app": "postgresql",
                "mode": "single",
                "leader": "jaime/0",
                "members": {},
                "incident": {"id": "agg1", "opened_at": "x"},
                "closed_at": None,
                "call_state": "done",
            },
            "redis": {
                "app": "redis",
                "mode": "single",
                "leader": "jaime/0",
                "members": {},
                "incident": {"id": "agg2", "opened_at": "x"},
                "closed_at": None,
                "call_state": "done",
            },
        }
        h.update_relation_data(rel, "jaime", {"aggregate": json.dumps(entries)})
        h.update_config({"mode": "suggest"})
        with (
            mock.patch.object(JaimeCharm, "_monitored_applications", return_value=["postgresql", "redis"]),
            mock.patch.object(JaimeCharm, "_run_mode_logic") as run,
            pytest.raises(ActionFailed),
        ):
            h.run_action("get-suggestion")
        assert run.call_count == 0

    def test_list_suggestions_ambiguous_fails_without_id(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        entries = {
            "postgresql": {
                "app": "postgresql",
                "mode": "single",
                "leader": "jaime/0",
                "members": {},
                "incident": {"id": "agg1", "opened_at": "x"},
                "closed_at": None,
                "call_state": "done",
            },
            "redis": {
                "app": "redis",
                "mode": "single",
                "leader": "jaime/0",
                "members": {},
                "incident": {"id": "agg2", "opened_at": "x"},
                "closed_at": None,
                "call_state": "done",
            },
        }
        h.update_relation_data(rel, "jaime", {"aggregate": json.dumps(entries)})
        h.update_config({"mode": "suggest"})
        with (
            mock.patch.object(JaimeCharm, "_monitored_applications", return_value=["postgresql", "redis"]),
            pytest.raises(ActionFailed) as exc,
        ):
            h.run_action("list-suggestions")
        assert "pass incident-id" in str(exc.value)

    def test_follower_ask_aggregate_redirect_includes_id(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=False)
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        entry = {
            "app": "postgresql",
            "mode": "single",
            "leader": "jaime/1",
            "members": {"jaime/0": "a"},
            "incident": {"id": "agg-777", "opened_at": "x"},
            "closed_at": None,
        }
        h.update_relation_data(rel, "jaime", {"leader": "jaime/1", "aggregate": json.dumps({"postgresql": entry})})
        h.update_config({"mode": "suggest"})
        with pytest.raises(ActionFailed) as exc:
            h.run_action("ask", params={"question": "why", "incident-id": "agg-777"})
        assert "incident-id=agg-777" in str(exc.value)

    def test_get_suggestion_unknown_incident_id_fails(self, tmp_path):
        # An explicit id that names neither an open aggregate nor a matching
        # per-unit incident must fail, not silently serve an unrelated one.
        h, _rel = make_harness(tmp_path, peers=[], leader=True)
        seed_incident(h, "postgresql/0", "a")
        h.update_config({"mode": "suggest"})
        with mock.patch.object(JaimeCharm, "_run_mode_logic") as run, pytest.raises(ActionFailed) as exc:
            h.run_action("get-suggestion", params={"incident-id": "does-not-exist"})
        assert "does-not-exist" in str(exc.value)
        assert run.call_count == 0


class TestAggregateAiError:
    """A failed automatic call is surfaced on the leader and cleared on success."""

    def _entry(self, error="AI provider error: boom"):
        return {
            "app": "postgresql",
            "mode": "single",
            "leader": "jaime/0",
            "members": {"jaime/0": "a"},
            "incident": {"id": "agg1", "opened_at": "x"},
            "closed_at": None,
            "call_state": "done",
            "members_hash": "h",
            "ai_error": error,
        }

    def test_show_status_exposes_aggregate_ai_error(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        h.update_relation_data(rel, "jaime", {"aggregate": json.dumps({"postgresql": self._entry()})})
        records = json.loads(h.run_action("show-status").results["result"])
        cluster = [record for record in records if record.get("cluster")]
        assert cluster and cluster[0]["ai-error"] == "AI provider error: boom"

    def test_reconcile_blocks_leader_status(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        h.update_relation_data(rel, "jaime", {"aggregate": json.dumps({"postgresql": self._entry()})})
        h.charm._reconcile_aggregate_status()
        assert isinstance(h.charm.unit.status, BlockedStatus)
        assert "boom" in h.charm.unit.status.message

    def test_reconcile_without_error_keeps_status(self, tmp_path):
        h, _rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        h.charm.unit.status = ActiveStatus("Ready")
        h.charm._reconcile_aggregate_status()
        assert isinstance(h.charm.unit.status, ActiveStatus)

    def test_successful_get_suggestion_clears_ai_error(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        h.update_relation_data(rel, "jaime", {"aggregate": json.dumps({"postgresql": self._entry()})})
        report_dir = tmp_path / "reports"
        report_dir.mkdir(exist_ok=True)
        (report_dir / "agg1.md").write_text("report body")
        h.update_config({"mode": "suggest"})
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h.run_action("get-suggestion", params={"incident-id": "agg1"})
        assert not entries_of(h)["postgresql"].get("ai_error")


class TestPendingAutoSuggestConsumption:
    """The aggregate call consumes the leader's deferred per-unit auto-suggest."""

    def _leader_with_pending_incident(self, tmp_path):
        h, rel = make_harness(tmp_path, peers=["jaime/1"], leader=True)
        seed_incident(h, "postgresql/0", "a")
        h.charm._status_tracker._state["postgresql/0"]["incident"]["pending_auto_suggest"] = True
        set_peer(h, rel, "jaime/1", peer_state("jaime/1"))
        h.charm._publish_cluster_state()
        return h, rel

    def _pending(self, h):
        return h.charm._status_tracker.current_incident("postgresql/0").get("pending_auto_suggest", False)

    def test_successful_aggregate_call_consumes_intent(self, tmp_path):
        h, _rel = self._leader_with_pending_incident(tmp_path)
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=_suggestion()):
            h.charm._aggregate()
        assert self._pending(h) is False

    def test_failed_aggregate_call_still_consumes_intent(self, tmp_path):
        h, _rel = self._leader_with_pending_incident(tmp_path)
        # A provider failure leaves call_state done, so the deferred intent must
        # still be consumed rather than resuming as a second per-unit call later.
        h.charm._last_ai_error = "AI provider error: boom"
        with mock.patch.object(JaimeCharm, "_run_mode_logic", return_value=None):
            h.charm._aggregate()
        assert self._pending(h) is False
        assert entries_of(h)["postgresql"]["call_state"] == "done"
