import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
import uuid

import pytest

from scripts import redis_ops as ops


OK_INFO = """# Persistence
loading:0
aof_enabled:1
aof_last_bgrewrite_status:ok
aof_last_write_status:ok
rdb_last_bgsave_status:ok
used_memory:100
used_memory_rss:120
maxmemory:320
maxmemory_policy:volatile-lru
"""


@pytest.mark.parametrize("change,field", [
    ("aof_last_write_status:err", "aof_last_write_status"),
    ("aof_last_bgrewrite_status:err", "aof_last_bgrewrite_status"),
    ("rdb_last_bgsave_status:err", "rdb_last_bgsave_status"),
    ("aof_enabled:0", "aof_enabled"),
    ("loading:1", "loading"),
    ("used_memory:300", "used_memory"),
    ("used_memory_rss:740", "used_memory_rss"),
    ("maxmemory:768", "maxmemory"),
])
def test_persistence_and_memory_alerts(change, field):
    assert not ops.redis_alerts(OK_INFO, 768)
    assert field in " ".join(ops.redis_alerts(OK_INFO + change, 768))
    assert ops.redis_alerts("NOAUTH Authentication required.", 768)


def test_check_warns_even_when_redis_cannot_start(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "host_metrics", lambda path: {
        "disk_percent": 98, "inode_percent": 98, "overcommit_memory": "0",
        "memory_percent": 97, "thp": "[always] madvise never",
    })
    alerts = ops.check({
        "data": tmp_path, "state": "restarting", "restarts": 4, "oom": True,
        "health": "unhealthy", "memory": 768,
    })
    for name in ("disk", "inode", "overcommit_memory", "memory", "thp", "restarts", "oom", "restarting"):
        assert name in " ".join(alerts)


def test_unsupported_inode_counts_never_show_negative_usage(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "statvfs", lambda path: SimpleNamespace(f_files=999, f_favail=1000999),
                        raising=False)
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda path: SimpleNamespace(total=100, free=50))
    monkeypatch.setattr(Path, "read_text", lambda p: "MemAvailable: 1024 kB\nMemTotal: 2048 kB\n"
                        if p.name == "meminfo" else "1")
    assert ops.host_metrics(tmp_path)["inode_percent"] is None


def test_failed_validation_leaves_no_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "export_rdb", lambda cid, stream: stream.write(b"truncated"))
    def fail(image, stream):
        raise RuntimeError("RDB")

    monkeypatch.setattr(ops, "verify_rdb", fail)
    output = tmp_path / "redis.rdb"
    with pytest.raises(RuntimeError, match="RDB"):
        ops.backup({"id": "abc", "image": "image"}, output)
    assert not list(tmp_path.iterdir())
    output.write_bytes(b"old")
    with pytest.raises(FileExistsError):
        ops.backup({"id": "abc", "image": "image"}, output)
    assert output.read_bytes() == b"old"


@pytest.fixture
def isolated_redis(tmp_path, monkeypatch):
    if os.environ.get("TEST_REDIS_DOCKER") != "1":
        pytest.skip("需要显式允许启动临时 Redis 8 容器")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "notify-redis-test-" + uuid.uuid4().hex)
    monkeypatch.setenv("COMPOSE_FILE", str(tmp_path / "compose.yaml"))
    data = tmp_path / "redis"
    data.mkdir(mode=0o777)
    data.chmod(0o777)
    (tmp_path / "compose.yaml").write_text("""
services:
  redis:
    image: redis:8-alpine
    pull_policy: never
    network_mode: none
    user: redis
    environment:
      REDIS_PASSWORD: test-only
    command: [redis-server, --requirepass, test-only, --appendonly, "yes", --maxmemory, 320mb, --maxmemory-policy, volatile-lru]
    volumes: ["./redis:/data"]
    mem_limit: 768m
    healthcheck:
      test: [CMD-SHELL, "REDISCLI_AUTH=test-only redis-cli ping | grep -q PONG"]
      interval: 1s
      retries: 15
""", encoding="utf-8")
    compose = ["docker", "compose"]
    try:
        subprocess.run([*compose, "up", "-d", "--wait", "--wait-timeout", "30"], check=True)
        subprocess.run([*compose, "exec", "-T", "-e", "REDISCLI_AUTH=test-only", "redis",
                        "redis-cli", "-e", "SET", "sample", "queued"], check=True)
        yield data
    finally:
        subprocess.run([*compose, "down"], check=True)


def test_real_snapshot_is_loadable(isolated_redis, tmp_path):
    server = ops.inspect_redis()
    assert server["data"].samefile(isolated_redis)
    info = ops.cli(server["id"], "INFO", "persistence", "memory").decode()
    assert not ops.redis_alerts(info, server["memory"])
    output = tmp_path / "backup" / "redis.rdb"
    ops.backup(server, output)
    result = subprocess.check_output([
        "docker", "run", "--rm", "--network", "none", "--user", "redis",
        "--entrypoint", "sh", "-i", server["image"], "-ec",
        "cd /tmp; cat > dump.rdb; redis-server --daemonize yes --dir /tmp; sleep 1; redis-cli get sample",
    ], input=output.read_bytes())
    assert result.strip() == b"queued"


def test_backup_rejects_unexpected_files(tmp_path):
    tree = tmp_path / "data"
    tree.mkdir()
    segment = tree / "segment"
    segment.write_bytes(b"payload")
    try:
        os.link(segment, tree / "linked")
    except PermissionError:
        pytest.skip("当前沙箱禁止创建硬链接")
    with pytest.raises(RuntimeError, match="链接"):
        ops.file_hashes(tree)


def test_repair_rejects_non_terminal_and_live_instance(monkeypatch, tmp_path):
    server = {"id": "abc", "data": tmp_path, "state": "running"}
    monkeypatch.setattr(ops.sys.stdin, "isatty", lambda: False)
    with pytest.raises(RuntimeError, match="终端"):
        ops.repair(server, tmp_path)
    monkeypatch.setattr(ops.sys.stdin, "isatty", lambda: True)
    with pytest.raises(RuntimeError, match="running"):
        ops.repair(server, tmp_path)
    assert not list(tmp_path.iterdir())


def test_real_repair_cancel_then_confirm(isolated_redis, tmp_path, monkeypatch):
    subprocess.run(["docker", "compose", "stop", "redis"], check=True)
    segment, = (isolated_redis / "appendonlydir").glob("*.incr.aof")
    original = segment.read_bytes()
    segment.write_bytes(original + b"BAD\n")
    backups = tmp_path / "backups"
    server = ops.inspect_redis()
    monkeypatch.setattr(ops.sys.stdin, "isatty", lambda: True)

    def answer(prompt):
        assert "4" in prompt
        assert segment.name in prompt
        snapshots = list(backups.glob("*/data/appendonlydir/*.incr.aof"))
        assert snapshots and snapshots[0].read_bytes() == original + b"BAD\n"
        return "no"

    monkeypatch.setattr("builtins.input", answer)
    with pytest.raises(RuntimeError, match="取消"):
        ops.repair(server, backups)
    assert ops.inspect_redis()["state"] == "exited"
    assert segment.read_bytes() == original + b"BAD\n"
    monkeypatch.setattr("builtins.input", lambda prompt: "REPAIR")
    ops.repair(server, backups)
    assert ops.inspect_redis()["health"] == "healthy"
    assert ops.cli(server["id"], "GET", "sample").strip() == b"queued"
    assert len(list(backups.glob("*/data/appendonlydir/*.incr.aof"))) == 2
