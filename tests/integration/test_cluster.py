"""Integration tests for clustered operation (Phase 7, spec section 6).

Covers structure that does not need an AI provider: a multi-unit fault forms one
leader-owned aggregate entry, a follower omits it, and recovery closes it. The
one-call ownership, stale-peer labelling, leader-change continuity and
same-machine dedup are covered deterministically by the unit suites.

Requires a bootstrapped machine controller (LXD).
"""

import json

import jubilant
import pytest

from .conftest import (
    FAILURE_TIMEOUT_MINUTES,
    JAIME_APP,
    PRINCIPAL_APP,
    PRINCIPAL_BASE,
    PRINCIPAL_CHANNEL,
)

pytestmark = pytest.mark.integration

UNITS = [f"{PRINCIPAL_APP}/{index}" for index in range(3)]


@pytest.fixture(scope="module")
def deployed(juju, machine_charm):
    """A three-unit principal with a Jaime subordinate per unit, provider off."""
    juju.deploy(PRINCIPAL_APP, channel=PRINCIPAL_CHANNEL, base=PRINCIPAL_BASE, num_units=3)
    juju.deploy(
        machine_charm,
        JAIME_APP,
        config={
            "mode": "observe",
            "provider": "none",
            "failure-timeout-minutes": FAILURE_TIMEOUT_MINUTES,
            "cooldown-minutes": 1,
            "watch-statuses": "error,blocked",
        },
    )
    juju.wait(lambda s: jubilant.all_active(s, PRINCIPAL_APP))
    juju.integrate(JAIME_APP, PRINCIPAL_APP)
    juju.wait(lambda s: jubilant.all_active(s, PRINCIPAL_APP, JAIME_APP))
    return juju


def _set_status(juju, unit: str, status: str, message: str) -> None:
    juju.exec("status-set", status, message, unit=unit)


def jaime_leader(juju) -> str:
    for name, info in juju.status().get_units(JAIME_APP).items():
        if info.leader:
            return name
    raise AssertionError("no Jaime leader unit found")


def jaime_followers(juju) -> list[str]:
    leader = jaime_leader(juju)
    return [name for name in juju.status().get_units(JAIME_APP) if name != leader]


def cluster_records(juju, unit: str) -> list[dict]:
    task = juju.run(unit, "show-status")
    assert task.success, "show-status failed"
    return [record for record in json.loads(task.results["result"]) if record.get("cluster")]


def _relation_value(juju, unit: str, key: str) -> str:
    """Read one value from a unit's own side of the ``cluster`` peer relation."""
    ids = juju.exec("relation-ids", "cluster", unit=unit).stdout
    relation_ids = [line.strip() for line in ids.splitlines() if line.strip()]
    assert relation_ids, "no cluster relation id"
    try:
        task = juju.exec("relation-get", "-r", relation_ids[0], key, unit, unit=unit)
    except jubilant.TaskError:
        return ""
    return task.stdout


class TestClusterIncident:
    def test_two_unit_fault_forms_one_cluster_entry(self, deployed):
        for unit in UNITS[:2]:
            _set_status(deployed, unit, "blocked", "cluster test fault")
        leader = jaime_leader(deployed)

        def one_cluster(_status):
            records = [r for r in cluster_records(deployed, leader) if r.get("mode") == "cluster"]
            return len(records) == 1 and len(records[0].get("members", [])) >= 2

        deployed.wait(one_cluster, timeout=15 * 60)

        records = [r for r in cluster_records(deployed, leader) if r.get("mode") == "cluster"]
        assert len(records) == 1
        assert len(records[0]["members"]) >= 2

    def test_follower_omits_cluster_entry(self, deployed):
        followers = jaime_followers(deployed)
        assert followers
        assert cluster_records(deployed, followers[0]) == []

    def test_recovery_closes_cluster_entry(self, deployed):
        for unit in UNITS:
            _set_status(deployed, unit, "active", "recovered")
        leader = jaime_leader(deployed)
        deployed.wait(lambda _status: cluster_records(deployed, leader) == [], timeout=15 * 60)
        assert cluster_records(deployed, leader) == []


class TestDatabagBudget:
    def test_published_values_stay_bounded_with_three_peers(self, deployed):
        """The per-unit state stays tiny with three peers sharing the relation."""
        total = 0
        for unit in deployed.status().get_units(JAIME_APP):
            state = _relation_value(deployed, unit, "state")
            assert state, f"no state published for {unit}"
            assert len(state.encode()) < 4 * 1024
            total += len(state.encode())
        assert total < 16 * 1024
