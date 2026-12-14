import json
import sqlite3
import time

import pytest

from scripts import ops


def test_diagnose_redis_classifies_errors_without_leaking_logs():
    lines = "token=SECRET bad file format reading the append only file appendonly.aof.4.incr.aof\n"
    report = ops.redis_log_hints(lines + "No space left on device\nPermission denied\n")
    assert "AOF" in report and "磁盘" in report and "权限" in report
    assert "SECRET" not in report
    assert not ops.redis_log_hints("Ready to accept connections")


def test_diagnose_reports_service_failures_and_unbounded_logs():
    state = {"Status": "exited", "ExitCode": 0, "OOMKilled": False}
    log = {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}}
    assert not ops.container_issues("init-data", state, 0, log)
    assert ops.container_issues("worker", state, 0, log)
    state.update(Status="running", Health={"Status": "healthy"})
    assert not ops.container_issues("worker", state, 0, log)
    state.update(Health={"Status": "unhealthy"}, OOMKilled=True)
    issues = " ".join(ops.container_issues("redis", state, 5, {"Type": "json-file", "Config": {}}))
    for label in ["unhealthy", "OOM", "5", "日志"]:
        assert label in issues


def test_readonly_monitor_snapshot_masks_identifiers_and_detects_stale_data(tmp_path):
    db = sqlite3.connect(tmp_path / "notify.db")
    db.execute("CREATE TABLE monitor_state(key text, value text)")
    snapshot = {"at": time.time() - 3600, "issues": {"redis": "secret", "private": "token"},
                "values": {"queue": 30, "dtk": False, "author": "sensitive"}}
    db.execute("INSERT INTO monitor_state VALUES('snapshot', ?)", (json.dumps(snapshot),))
    db.commit()
    db.close()
    issues = " ".join(ops.monitor_issues(tmp_path))
    assert "redis" in issues and "过期" in issues
    assert "secret" not in issues and "private" not in issues and "sensitive" not in issues


def test_diagnose_without_redis_works_for_old_template(monkeypatch, tmp_path):
    monkeypatch.setattr(ops, "configuration", lambda: {"web": {}, "worker": {}})
    monkeypatch.setattr(ops, "inspect_service", lambda name: [])
    monkeypatch.setattr(ops, "health", lambda monitor: None)
    assert not ops.diagnose()
    monkeypatch.setattr(ops, "inspect_service", lambda name: [name + " unavailable"])
    assert ops.diagnose()


@pytest.mark.parametrize("payload", [
    {"ok": False, "fresh": True}, {"ok": True, "fresh": True}
])
def test_monitor_upstream_problem_is_distinct_from_stalled_monitor(monkeypatch, payload):
    monkeypatch.setattr(ops, "docker", lambda *args, **kwargs: json.dumps(payload))
    assert bool(ops.health(True)) == (not payload["ok"])
    payload["fresh"] = False
    with pytest.raises(RuntimeError):
        ops.health(True)
