"""Unit tests for the cluster payload module (Phase 7, spec tasks.md section 2)."""

import datetime

from jaime.cluster import (
    MAX_PAYLOAD_BYTES,
    PAYLOAD_BUDGET_BYTES,
    PAYLOAD_VERSION,
    bound_evidence,
    build_evidence,
    build_state,
    deserialize,
    incident_state,
    is_stale,
    payload_hash,
    serialize,
)

_NOW = datetime.datetime(2026, 12, 17, 12, 0, 0, tzinfo=datetime.timezone.utc)


def _context(**overrides):
    context = {
        "unit_logs": [
            "2026-12-17 10:00:00 ERROR nova-api connection refused",
            "2026-12-17 10:00:01 ERROR nova-api connection refused",
            "2026-12-17 10:00:02 ERROR nova-api connection refused",
            "2026-12-17 10:00:03 WARNING disk almost full",
            "2026-12-17 10:00:04 INFO normal line",
        ],
        "journal": ["2026-12-17 10:00:00 ERROR systemd unit failed"],
        "systemd_failed": ["nova-api.service"],
        "systemd_failed_detail": [
            {
                "unit": "nova-api.service",
                "status": "failed",
                "substate": "dead",
                "restarts": "4",
                "exec_main_status": "1",
            }
        ],
        "snap": {
            "services": [{"service": "nova.api"}],
            "failed_services": ["nova.api"],
            "logs": {"nova.api": ["2026-12-17 10:00:00 ERROR snap failed"]},
        },
        "snap_list": ["nova 1.0/stable"],
        "disk_usage": ["/ 90% used"] * 20,
        "memory_summary": ["Mem: 90% used"],
        "ss_connections": ["tcp LISTEN 0 128 0.0.0.0:80"],
        "firewall_rules": {"iptables": ["-A INPUT -j DROP"], "ufw": [], "nftables": []},
        "plan_results": {
            "processes": {"type": "plan", "items": [{"name": "nova", "running_count": 0, "status": "bad"}]},
            "network_ports": {"type": "plan", "items": [{"port": 80, "protocol": "tcp", "status": "closed"}]},
            "log_files": {
                "type": "plan",
                "items": [{"path": "/var/log/nova.log", "priority": "high", "status": "available"}],
            },
            "env_variables": {"type": "plan", "items": [{"name": "OS_TOKEN", "status": "set"}]},
            "health_commands": {
                "type": "plan",
                "items": [{"command": "nova status", "returncode": 1, "stdout": "down", "stderr": ""}],
            },
        },
        # Application-level evidence that must NOT be published.
        "charm_config": {"config_yaml": "options: {secret-option: {type: string}}"},
        "juju_config": {"secret-option": {"value": "secret:abc123"}},
        "app_metadata": {"name": "nova", "channel": "stable"},
    }
    context.update(overrides)
    return context


class TestBuildEvidence:
    def test_identity_and_version(self):
        evidence = build_evidence("jaime/0", "nova", _context())
        assert evidence["version"] == PAYLOAD_VERSION
        assert evidence["unit"] == "jaime/0"
        assert evidence["app"] == "nova"

    def test_application_level_evidence_excluded(self):
        blob = serialize(build_evidence("jaime/0", "nova", _context()))
        assert "charm_config" not in blob
        assert "juju_config" not in blob
        assert "app_metadata" not in blob
        assert "config_yaml" not in blob
        assert "secret:" not in blob

    def test_tier1_error_lines_filtered(self):
        errors = build_evidence("jaime/0", "nova", _context())["tier1"]["errors"]
        assert any("connection refused" in line for line in errors)
        assert not any("INFO normal line" in line for line in errors)

    def test_tier3_is_digest_only(self):
        disk = build_evidence("jaime/0", "nova", _context())["tier3"]["disk"]
        assert disk["count"] == 20
        assert len(disk["preview"]) <= 5

    def test_tier2_plan_sections(self):
        tier2 = build_evidence("jaime/0", "nova", _context())["tier2"]
        assert tier2["processes"]
        assert tier2["network_ports"]
        assert tier2["env_variables"] == ["OS_TOKEN (set)"]

    def test_log_file_excerpt_published(self):
        # A fault recorded only inside a plan log file must reach the leader, not
        # be reduced to the file's path and availability.
        context = _context()
        context["plan_results"]["log_files"]["items"] = [
            {
                "path": "/var/log/nova.log",
                "priority": "high",
                "status": "available",
                "lines": ["2026-12-17 10:00:00 ERROR boom", "2026-12-17 10:00:01 WARNING disk"],
            }
        ]
        log_files = build_evidence("jaime/0", "nova", context)["tier2"]["log_files"]
        assert log_files[0] == "/var/log/nova.log (high) -> available"
        assert any("ERROR boom" in line for line in log_files)
        assert any("WARNING disk" in line for line in log_files)

    def test_log_file_excerpt_redacted_and_capped(self):
        context = _context()
        context["plan_results"]["log_files"]["items"] = [
            {
                "path": "/var/log/nova.log",
                "priority": "high",
                "status": "available",
                "lines": [f"2026-12-17 10:00:00 ERROR Bearer abcdefghijklmnop {i}" for i in range(20)],
            }
        ]
        evidence = bound_evidence(build_evidence("jaime/0", "nova", context))
        blob = serialize(evidence)
        assert "abcdefghijklmnop" not in blob
        assert "[REDACTED]" in blob
        assert "tier2.log_files.lines->10" in evidence["omissions"]

    def test_secrets_redacted(self):
        context = _context(unit_logs=["2026-12-17 10:00:00 ERROR auth Bearer abcdefghijklmnop"])
        blob = serialize(bound_evidence(build_evidence("jaime/0", "nova", context)))
        assert "abcdefghijklmnop" not in blob
        assert "[REDACTED]" in blob

    def test_multiline_secret_redacted_across_lines(self):
        # The collector stores health-command stdout as one string and the
        # payload splits it into lines; a PEM block must still be caught as a
        # whole, or its body would reach the peer databag unredacted.
        key = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkq\n-----END PRIVATE KEY-----"
        context = _context()
        context["plan_results"]["health_commands"] = {
            "type": "plan",
            "items": [{"command": "cat key", "returncode": 0, "stdout": key, "stderr": ""}],
        }
        blob = serialize(bound_evidence(build_evidence("jaime/0", "nova", context)))
        assert "MIIEvQIBADANBgkq" not in blob
        assert "[REDACTED]" in blob

    def test_long_multiline_secret_redacted_before_capping(self):
        # A key longer than the per-section line caps must still be scrubbed:
        # redacting after capping severs the BEGIN/END markers and leaks the body.
        key_lines = (
            ["-----BEGIN PRIVATE KEY-----"] + [f"MIIEline{i}" for i in range(60)] + ["-----END PRIVATE KEY-----"]
        )
        context = _context()
        context["plan_results"]["health_commands"] = {
            "type": "plan",
            "items": [{"command": "cat key", "returncode": 0, "stdout": "\n".join(key_lines), "stderr": ""}],
        }
        context["unit_logs"] = [f"2026-12-17 10:00:00 ERROR {line}" for line in key_lines]
        context["journal"] = [f"2026-12-17 10:00:00 WARNING {line}" for line in key_lines]
        blob = serialize(bound_evidence(build_evidence("jaime/0", "nova", context)))
        assert "MIIEline0" not in blob
        assert "MIIEline59" not in blob
        assert "[REDACTED]" in blob

    def test_empty_context_is_safe(self):
        assert build_evidence("jaime/0", "nova", {})["version"] == PAYLOAD_VERSION


class TestBoundEvidence:
    def _huge_context(self):
        context = _context()
        context["plan_results"]["processes"] = {
            "type": "plan",
            "items": [{"name": f"proc-{i}", "running_count": 1, "status": "ok"} for i in range(25)],
        }
        context["plan_results"]["env_variables"] = {
            "type": "plan",
            "items": [{"name": f"VAR_{i}", "status": "set"} for i in range(25)],
        }
        context["plan_results"]["health_commands"] = {
            "type": "plan",
            "items": [{"command": f"cmd-{i}", "returncode": 0, "stdout": "y" * 300, "stderr": ""} for i in range(25)],
        }
        return context

    def test_within_budget_when_small(self):
        evidence = bound_evidence(build_evidence("jaime/0", "nova", _context()))
        assert len(serialize(evidence)) <= PAYLOAD_BUDGET_BYTES
        assert evidence["truncated"] is False
        assert evidence["hash"]

    def test_over_budget_degrades_and_marks(self):
        evidence = bound_evidence(build_evidence("jaime/0", "nova", self._huge_context()), budget=2048)
        assert len(serialize(evidence)) <= 2048
        assert evidence["truncated"] is True
        assert evidence["omissions"]

    def test_per_section_cap_marks_without_budget_degradation(self):
        # 100 distinct journal lines cap to 20 and the payload still fits the
        # budget, so only the per-section marker discloses the discarded lines.
        context = _context(journal=[f"2026-12-17 10:00:00 WARNING distinct-{i}" for i in range(100)])
        evidence = bound_evidence(build_evidence("jaime/0", "nova", context))
        assert len(serialize(evidence)) <= PAYLOAD_BUDGET_BYTES
        assert evidence["truncated"] is True
        assert "tier1.journal->20" in evidence["omissions"]

    def test_section_item_cap_marks(self):
        context = _context()
        context["plan_results"]["env_variables"] = {
            "type": "plan",
            "items": [{"name": f"VAR_{i}", "status": "set"} for i in range(30)],
        }
        evidence = build_evidence("jaime/0", "nova", context)
        assert "tier2.env_variables->25" in evidence["omissions"]
        assert bound_evidence(evidence)["truncated"] is True

    def test_uncapped_sections_have_no_omissions(self):
        evidence = bound_evidence(build_evidence("jaime/0", "nova", _context()))
        assert evidence["omissions"] == []
        assert evidence["truncated"] is False

    def test_degradation_is_deterministic(self):
        context = self._huge_context()
        first = bound_evidence(build_evidence("jaime/0", "nova", context), budget=2048)
        second = bound_evidence(build_evidence("jaime/0", "nova", context), budget=2048)
        assert serialize(first) == serialize(second)

    def test_never_exceeds_hard_ceiling(self):
        evidence = bound_evidence(build_evidence("jaime/0", "nova", self._huge_context()))
        assert len(serialize(evidence)) <= MAX_PAYLOAD_BYTES

    def test_budget_enforced_with_few_long_lines(self):
        # Capping the number of lines is not enough: five ~2 KB lines in each of
        # errors and journal survive every count-based cut, so the payload must
        # cap line length to honour the budget.
        long = "E" * 2048
        context = _context(
            unit_logs=[f"2026-12-17 10:00:0{i} ERROR {long}-{i}" for i in range(5)],
            journal=[f"2026-12-17 10:00:0{i} WARNING {long}-{i}" for i in range(5)],
        )
        evidence = bound_evidence(build_evidence("jaime/0", "nova", context))
        assert len(serialize(evidence)) <= PAYLOAD_BUDGET_BYTES
        assert evidence["truncated"] is True


class TestHash:
    def test_hash_excludes_own_field(self):
        evidence = build_evidence("jaime/0", "nova", _context())
        evidence["hash"] = "deadbeef"
        assert payload_hash(evidence) == payload_hash({**evidence, "hash": "other"})

    def test_hash_changes_with_content(self):
        first = payload_hash(build_evidence("jaime/0", "nova", _context()))
        second = payload_hash(build_evidence("jaime/0", "nova", _context(unit_logs=["x"])))
        assert first != second

    def test_serialize_roundtrip(self):
        obj = {"a": 1, "b": ["x"]}
        assert deserialize(serialize(obj)) == obj

    def test_deserialize_malformed(self):
        assert deserialize("not json") == {}
        assert deserialize("[1, 2]") == {}


class TestStateAndStale:
    def test_state_shape(self):
        state = build_state("jaime/0", {"nova", "redis"}, {}, "2026-12-17T12:00:00+00:00")
        assert state["version"] == PAYLOAD_VERSION
        assert state["monitored_apps"] == ["nova", "redis"]
        assert state["open_incidents"] == {}

    def test_incident_state(self):
        entry = {
            "status": "error",
            "since": "2026-12-17T10:00:00+00:00",
            "message": "boom",
            "unhealthy_since": "2026-12-17T09:00:00+00:00",
            "incident": {"id": "abc"},
        }
        state = incident_state("nova/0", entry)
        assert state["incident_id"] == "abc"
        assert state["first_seen"] == "2026-12-17T09:00:00+00:00"

    def test_fresh_peer_not_stale(self):
        last = (_NOW - datetime.timedelta(minutes=4)).isoformat()
        assert is_stale(last, 5, now=_NOW) is False

    def test_stale_after_two_timeouts(self):
        last = (_NOW - datetime.timedelta(minutes=11)).isoformat()
        assert is_stale(last, 5, now=_NOW) is True

    def test_unknown_timestamp_is_stale(self):
        assert is_stale("", 5, now=_NOW) is True
