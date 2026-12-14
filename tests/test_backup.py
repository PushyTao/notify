import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
import uuid

import pytest

from scripts import backup


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = tmp_path / "custom-data" / "app"
    app.mkdir(parents=True)
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    Path("compose.yaml").write_text("services: {}")
    Path(".env").write_text("APP_SECRET_KEY=test-only")
    db = sqlite3.connect(app / "notify.db")
    db.executescript("""
        pragma journal_mode=WAL;
        create table settings(key text primary key, value text not null);
        insert into settings values('test','ok');
    """)
    try:
        yield app
    finally:
        db.close()


def test_online_backup_wal_config_status_and_tamper(deployment, tmp_path):
    directory = tmp_path / "sets"
    result = backup.run(deployment, directory, 7, full=False)
    assert (result / "compose.yaml").read_text() == "services: {}"
    assert (result / ".env").read_text() == "APP_SECRET_KEY=test-only"
    backup.verify(result, restore=True)
    db = sqlite3.connect(result / "notify.db")
    assert db.execute("select value from settings where key='test'").fetchone() == ("ok",)
    db.close()
    status = json.loads((deployment / "backup-status.json").read_text())
    assert not status["error"] and status["last_success"] > 0
    (result / ".env").write_text("modified")
    with pytest.raises(RuntimeError, match="SHA"):
        backup.verify(result)


def test_full_failure_preserves_previous_success_and_snapshots(deployment, tmp_path, monkeypatch):
    directory = tmp_path / "sets"
    result = backup.run(deployment, directory, 7, full=False)
    status = deployment / "backup-status.json"
    previous = json.loads(status.read_text())["last_success"]
    def fail(*args):
        raise RuntimeError("simulated postgres failure")

    monkeypatch.setattr(backup, "dump_postgres", fail)
    with pytest.raises(RuntimeError, match="postgres"):
        backup.run(deployment, directory, 7, full=True)
    failed = json.loads(status.read_text())
    assert failed["error"] and failed["last_success"] == previous
    assert list(directory.iterdir()) == [result]


def test_retention_only_prunes_expired_managed_sets(deployment, tmp_path):
    directory = tmp_path / "sets"
    old = backup.run(deployment, directory, 7, full=False)
    unknown = directory / "notify-20200101-000000"
    unknown.mkdir()
    (unknown / "keep").write_text("mine")
    fresh = backup.run(deployment, directory, 7, full=False)
    cutoff = time.time() - 8 * 86400
    os.utime(old, (cutoff, cutoff))
    os.utime(unknown, (cutoff, cutoff))
    backup.prune(directory, 7)
    assert not old.exists() and fresh.exists() and (unknown / "keep").exists()
    with pytest.raises(ValueError):
        backup.run(deployment, directory, 0, full=False)
    assert fresh.exists()


def test_refuse_empty_db_and_missing_full_files(deployment, tmp_path):
    empty = tmp_path / "empty.db"
    empty.touch()
    with pytest.raises((RuntimeError, sqlite3.DatabaseError)):
        backup.verify_sqlite(empty)
    result = backup.run(deployment, tmp_path / "sets", 7, full=False)
    manifest = json.loads((result / "manifest.json").read_text())
    manifest["full"] = True
    (result / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(RuntimeError):
        backup.verify(result)


def test_environment_data_dir_receives_preflight_failure(deployment, monkeypatch):
    monkeypatch.setenv("CHANGHONG_DATA_DIR", str(deployment.parent))

    def fail():
        raise RuntimeError("preflight")

    monkeypatch.setattr(backup, "deployment", fail)
    with pytest.raises(RuntimeError):
        backup.scheduled(Path("snapshots"), 7)
    assert json.loads((deployment / "backup-status.json").read_text())["error"] is True


@pytest.mark.skipif(os.getenv("TEST_BACKUP_DOCKER") != "1", reason="需要临时 PostgreSQL 和 Redis 8 容器")
def test_real_full_backup_and_isolated_restore(deployment, tmp_path, monkeypatch):
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "notify-backup-test-" + uuid.uuid4().hex)
    monkeypatch.setenv("COMPOSE_FILE", str(tmp_path / "compose.yaml"))
    redis = tmp_path / "redis"
    redis.mkdir()
    redis.chmod(0o777)
    Path("compose.yaml").write_text("""
services:
  web:
    image: pushytao/notify:latest
    volumes: ["./custom-data/app:/data"]
  postgres:
    image: timescale/timescaledb:2.32.0-pg17
    network_mode: none
    pull_policy: never
    environment: {POSTGRES_USER: dtk, POSTGRES_DB: dtk, POSTGRES_PASSWORD: test-only}
    healthcheck:
      test: [CMD, pg_isready, -h, 127.0.0.1, -U, dtk, -d, dtk]
      interval: 1s
      retries: 30
  redis:
    image: redis:8-alpine
    network_mode: none
    pull_policy: never
    user: redis
    volumes: ["./redis:/data"]
    command: [redis-server, --requirepass, test-only, --appendonly, "yes"]
    environment: {REDIS_PASSWORD: test-only}
""")
    compose = ["docker", "compose"]
    try:
        subprocess.run([*compose, "up", "-d", "--wait", "--wait-timeout", "60", "postgres", "redis"], check=True)
        subprocess.run([*compose, "exec", "-T", "postgres", "psql", "-U", "dtk", "-d", "dtk",
                        "-c", "CREATE TABLE sample(v int); INSERT INTO sample VALUES(42);"], check=True)
        app, full = backup.deployment()
        assert app.samefile(deployment) and full
        result = backup.run(app, tmp_path / "sets", 7, full)
        backup.verify(result, restore=True)
        (result / "dtk.dump").write_bytes(b"bad")
        with pytest.raises(RuntimeError, match="SHA"):
            backup.verify(result)
    finally:
        subprocess.run([*compose, "down", "-v"], check=True)
