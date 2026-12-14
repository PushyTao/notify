import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import uuid

import pytest

from scripts import ops_upgrade as ops


def test_upgrade_accepts_backup_settings(monkeypatch):
    calls = []
    monkeypatch.setattr(ops, "upgrade", lambda directory, days: calls.append((directory, days)))
    monkeypatch.setenv("BACKUP_DIR", "daily")
    monkeypatch.setenv("BACKUP_KEEP_DAYS", "30")
    monkeypatch.setattr(sys, "argv", ["ops.py", "upgrade", "--keep-days", "5"])
    mask = os.umask(0o077)
    try:
        assert ops.ops.main() == 0
    finally:
        os.umask(mask)
    assert calls == [(Path("daily"), 5)]


def test_schema_guard_tracks_version_and_structure_but_allows_new_rows(tmp_path):
    db = sqlite3.connect(tmp_path / "notify.db")
    db.execute("CREATE TABLE settings(key TEXT, value TEXT)")
    before = ops.schema(tmp_path)
    db.execute("INSERT INTO settings VALUES('test', '1')")
    db.commit()
    assert ops.schema(tmp_path) == before
    db.execute("PRAGMA user_version=42")
    assert ops.schema(tmp_path) != before
    db.execute("PRAGMA user_version=0")
    db.execute("ALTER TABLE settings ADD COLUMN note TEXT")
    assert ops.schema(tmp_path) != before
    db.close()


def test_upgrade_must_not_pull_when_backup_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(ops, "configuration", lambda **kwargs: {
        "web": {"image": "notify:test"}, "worker": {"image": "notify:test"},
    })
    monkeypatch.setattr(ops, "current_image", lambda names: "sha256:" + "a" * 64)
    monkeypatch.setattr(ops.backup, "deployment", lambda: (tmp_path, False))
    def fail_backup(*args):
        raise OSError("disk full")

    monkeypatch.setattr(ops.backup, "run", fail_backup)
    monkeypatch.setattr(ops, "pull", lambda: pytest.fail("must not pull"))
    with pytest.raises(OSError, match="disk full"):
        ops.upgrade(tmp_path / "snapshots", 7)


@pytest.mark.skipif(os.getenv("TEST_OPS_DOCKER") != "1", reason="需要独立 Docker 测试项目")
@pytest.mark.parametrize("migrate", [None, False, True])
def test_real_upgrade_rollback_and_schema_guard(monkeypatch, tmp_path, migrate):
    project = "notify-ops-test-" + uuid.uuid4().hex
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", project)
    monkeypatch.setenv("COMPOSE_FILE", str(tmp_path / "compose.yaml"))
    monkeypatch.setenv("NOTIFY_IMAGE", project + ":new")
    app = tmp_path / "data"
    app.mkdir()
    db = sqlite3.connect(app / "notify.db")
    db.execute("CREATE TABLE settings(key TEXT, value TEXT)")
    db.close()
    Path("compose.yaml").write_text("""
x-service: &service
  image: ${NOTIFY_IMAGE}
  network_mode: none
  pull_policy: never
  volumes: ["./data:/data"]
  logging:
    driver: json-file
    options: {max-size: "10m", max-file: "3"}
  healthcheck:
    test: [CMD, python, -c, "import sys; sys.exit(0)"]
    interval: 1s
services:
  web:
    <<: *service
    entrypoint: [python, -c]
    command:
      - |
        from http.server import HTTPServer, BaseHTTPRequestHandler
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
        HTTPServer(('127.0.0.1',8080),Handler).serve_forever()
  worker:
    <<: *service
    entrypoint: [sleep, "600"]
""")
    docker = ops.docker
    monkeypatch.setattr(ops, "pull", lambda: docker("tag", "pushytao/notify:latest", project + ":new"))
    monkeypatch.setattr(ops, "rollback_tag", lambda: project + ":rollback")
    try:
        docker("tag", "pushytao/notify:0.1.0", project + ":new")
        docker("compose", "up", "-d", "--wait", "--wait-timeout", "30")
        assert ops.ops.diagnose() == []
        old = ops.current_image(["web", "worker"])
        deploy = ops.deploy

        def fail_first(names, image=None):
            deploy(names, image)
            if image is None and migrate is not None:
                assert ops.current_image(names) != old
                if migrate:
                    db = sqlite3.connect(app / "notify.db")
                    db.execute("ALTER TABLE settings ADD COLUMN note TEXT")
                    db.close()
                raise RuntimeError("模拟新版本检测失败")

        monkeypatch.setattr(ops, "deploy", fail_first)
        if migrate is None:
            ops.upgrade(tmp_path / "backups", 7)
            assert ops.current_image(["web", "worker"]) != old
            assert not ops.ops.diagnose()
            return
        with pytest.raises(RuntimeError, match="架构" if migrate else "已回滚"):
            ops.upgrade(tmp_path / "backups", 7)
        assert list((tmp_path / "backups").glob("notify-*/notify.db"))
        if migrate:
            assert not docker("compose", "ps", "-q").strip()
        else:
            assert ops.current_image(["web", "worker"]) == old
            assert not ops.ops.diagnose()
    finally:
        docker("compose", "down", "-t", "2")
        for tag in ("new", "rollback"):
            subprocess.run(["docker", "image", "rm", project + ":" + tag], check=False)
