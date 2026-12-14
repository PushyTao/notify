"""在部署目录在线备份长虹和完整采集版，详见 docs/backup.md。"""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

if __package__:
    from . import redis_ops
else:
    import redis_ops


docker = redis_ops.docker
FORMAT = "notify-backup-v1"


def deployment():
    services = json.loads(docker("compose", "config", "--format", "json"))["services"]
    data, = [Path(v["source"]) for v in services["web"]["volumes"]
             if v["target"] == "/data" and v["type"] == "bind"]
    if not data.is_dir() or data.is_symlink():
        raise RuntimeError("未找到本机应用数据目录")
    if ("postgres" in services) != ("redis" in services):
        raise RuntimeError("需同时配置 PostgreSQL 和 Redis，拒绝不完整备份")
    return data, "postgres" in services


def verify_sqlite(path):
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError("SQLite 完整性检查失败")
        db.execute("SELECT key, value FROM settings LIMIT 1").fetchone()


def snapshot_sqlite(source, target):
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        with closing(sqlite3.connect(target)) as out:
            db.backup(out)
            out.execute("PRAGMA journal_mode=DELETE")


def dump_postgres(target):
    cid, = docker("compose", "ps", "-q", "postgres").decode().split()
    image = docker("inspect", "--format", "{{.Image}}", cid).decode().strip()
    with target.open("xb") as output:
        docker("exec", cid, "sh", "-ec",
               'PGPASSWORD="$POSTGRES_PASSWORD" exec pg_dump -h 127.0.0.1 -U dtk -d dtk -Fc',
               stdout=output, timeout=3600)
    return image


def restore_postgres(target, image):
    # 只在隔离容器的临时数据库中执行，禁止发布端口或挂载宿主机目录。
    cid = docker("run", "--network", "none", "-d", "-e", "POSTGRES_DB=dtk", "-e",
                 "POSTGRES_USER=dtk", "-e", "POSTGRES_HOST_AUTH_METHOD=trust", image).decode().strip()
    try:
        docker("exec", cid, "sh", "-ec",
               "until pg_isready -h 127.0.0.1 -U dtk -d dtk; do sleep 1; done", timeout=90)
        sql = ("exec", cid, "psql", "-v", "ON_ERROR_STOP=1", "-U", "dtk", "-d", "dtk", "-c")
        docker(*sql, "CREATE EXTENSION IF NOT EXISTS timescaledb; SELECT timescaledb_pre_restore();")
        with target.open("rb") as stream:
            docker("exec", "-i", cid, "pg_restore", "--exit-on-error", "--no-owner", "--no-acl",
                   "-U", "dtk", "-d", "dtk", stdin=stream, timeout=3600)
        docker(*sql, "SELECT timescaledb_post_restore();")
    finally:
        docker("rm", "-fv", cid)


def hashes(folder):
    result = redis_ops.file_hashes(folder)
    result.pop("manifest.json", None)
    return result


def verify(folder, restore=False):
    meta = json.loads((folder / "manifest.json").read_text())
    required = {"notify.db", "compose.yaml"}
    if meta["full"]:
        required.update(["dtk.dump", "redis.rdb"])
    if meta["format"] != FORMAT or not required.issubset(meta["sha256"]) or hashes(folder) != meta["sha256"]:
        raise RuntimeError("备份清单或 SHA-256 校验失败")
    verify_sqlite(folder / "notify.db")
    if not meta["full"]:
        return
    pg, redis = meta["postgres"], meta["redis"]
    if not all(re.fullmatch("sha256:[0-9a-f]{64}", value) for value in [pg, redis]):
        raise RuntimeError("备份镜像 ID 无效")
    with (folder / "dtk.dump").open("rb") as stream:
        docker("run", "--rm", "--network", "none", "-i", "--entrypoint", "pg_restore",
               pg, "--file=/dev/null", stdin=stream, timeout=3600)
    with (folder / "redis.rdb").open("rb") as stream:
        redis_ops.verify_rdb(redis, stream)
    if restore:
        restore_postgres(folder / "dtk.dump", pg)
        with (folder / "redis.rdb").open("rb") as stream:
            docker("run", "--rm", "--network", "none", "-i", "--user", "redis",
                   "--entrypoint", "sh", redis, "-ec",
                   "cd /tmp; cat > dump.rdb; redis-server --daemonize yes --dir /tmp; "
                   "until redis-cli -e ping | grep -q PONG; do sleep 1; done; redis-cli -e dbsize",
                   stdin=stream, timeout=180)


def prune(directory, days):
    if days < 1:
        raise ValueError("至少保留 1 天")
    cutoff = time.time() - days * 86400
    for path in directory.glob("notify-*"):
        if (not re.fullmatch(r"notify-\d{8}-\d{6}-[0-9a-f]{8}", path.name)
                or path.is_symlink() or not path.is_dir() or path.stat().st_mtime >= cutoff):
            continue
        manifest = path / "manifest.json"
        if not manifest.is_file() or manifest.is_symlink():
            continue
        meta = json.loads(manifest.read_text())
        if meta.get("format") == FORMAT and meta.get("sha256") == hashes(path):
            shutil.rmtree(path)


def write_status(app, failed):
    status = app / "backup-status.json"
    now = time.time()
    try:
        previous = json.loads(status.read_text())["last_success"]
    except (OSError, ValueError, KeyError):
        previous = None
    with tempfile.TemporaryDirectory(dir=app) as work:
        temp = Path(work) / status.name
        temp.write_text(json.dumps(dict(last_success=previous if failed else now,
                                        last_attempt=now, error=failed)))
        temp.chmod(0o644)
        os.replace(temp, status)


def run(app, directory, days, full):
    try:
        if days < 1:
            raise ValueError("至少保留 1 天")
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        name = time.strftime("notify-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
        target = directory / name
        with tempfile.TemporaryDirectory(dir=directory) as temp:
            folder = Path(temp)
            config = Path(os.environ.get("COMPOSE_FILE", "compose.yaml"))
            if not config.stat().st_size:
                raise RuntimeError("Compose 配置为空")
            shutil.copyfile(config, folder / "compose.yaml")
            if Path(".env").is_file():
                shutil.copyfile(".env", folder / ".env")
            snapshot_sqlite(app / "notify.db", folder / "notify.db")
            meta = {"format": FORMAT, "full": full}
            if full:
                meta["postgres"] = dump_postgres(folder / "dtk.dump")
                server = redis_ops.inspect_redis()
                meta["redis"] = server["image"]
                redis_ops.backup(server, folder / "redis.rdb")
            meta["sha256"] = hashes(folder)
            (folder / "manifest.json").write_text(json.dumps(meta, indent=2))
            verify(folder)
            folder.rename(target)
        prune(directory, days)
    except Exception:
        write_status(app, True)
        raise
    write_status(app, False)
    return target


def scheduled(directory, days):
    try:
        app, full = deployment()
    except Exception:
        # Compose 解析失败时只认显式指定的路径，避免误写其他部署。
        fallback = os.getenv("CHANGHONG_DATA_DIR")
        if fallback:
            app = Path(fallback) / "app"
            if not app.is_symlink() and (app / "notify.db").is_file():
                write_status(app, True)
        raise
    return run(app, directory, days, full)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("run")
    create.add_argument("--directory", type=Path, default=os.getenv("BACKUP_DIR", "backups/notify"))
    create.add_argument("--keep-days", type=int, default=os.getenv("BACKUP_KEEP_DAYS", "7"))
    validate = commands.add_parser("verify")
    validate.add_argument("folder", type=Path)
    validate.add_argument("--restore-test", action="store_true")
    args = parser.parse_args()
    if args.command == "verify":
        verify(args.folder, args.restore_test)
        print("备份检查通过", args.folder)
    else:
        print("备份完成", scheduled(args.directory, args.keep_days))


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, ValueError, sqlite3.Error, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"备份操作失败：{exc}")
