"""在完整部署的 compose.yaml 所在目录运行，详见 docs/redis.md。"""

import argparse
import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def docker(*args, **kwargs):
    return subprocess.run(
        ["docker", *args], check=True, timeout=kwargs.pop("timeout", 60),
        stdout=kwargs.pop("stdout", subprocess.PIPE), **kwargs,
    ).stdout


def inspect_redis():
    ids = docker("compose", "ps", "-aq", "redis").split()
    if len(ids) != 1:
        raise RuntimeError("当前 Compose 项目必须恰有一个 Redis 容器")
    # 不读取或打印包含密码的 Config.Env。
    fmt = ('{{.Id}} {{.Image}} {{.State.Status}} {{.RestartCount}} {{.State.OOMKilled}} '
           '{{.HostConfig.Memory}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} '
           '{{json .Mounts}}')
    raw = docker("inspect", "--format", fmt, ids[0].decode()).decode()
    cid, image, state, restarts, oom, memory, health, mounts = raw.split(" ", 7)
    paths = [Path(m["Source"]) for m in json.loads(mounts)
             if m["Type"] == "bind" and m["Destination"] == "/data"]
    if len(paths) != 1 or not paths[0].is_dir() or paths[0].is_symlink():
        raise RuntimeError("未找到本机 Redis /data 绑定目录，请检查 Docker 上下文及挂载")
    return dict(id=cid, image=image, state=state, restarts=int(restarts), oom=oom == "true",
                memory=int(memory), health=health, data=paths[0])


def cli(cid, *args, **kwargs):
    return docker("exec", cid, "sh", "-ec",
                  'export REDISCLI_AUTH="$REDIS_PASSWORD"; exec redis-cli -e "$@"',
                  "redis-cli", *args, **kwargs)


def redis_alerts(info, limit):
    fields = dict(line.split(":", 1) for line in info.splitlines() if ":" in line)
    expected = {"loading": "0", "aof_enabled": "1", "aof_last_bgrewrite_status": "ok",
                "aof_last_write_status": "ok", "rdb_last_bgsave_status": "ok"}
    alerts = [f"{k}={fields.get(k, 'unknown')}" for k, v in expected.items() if fields.get(k) != v]
    maximum = int(fields.get("maxmemory", "0"))
    if not maximum or limit < 2 * maximum:
        alerts.append(f"maxmemory={maximum}，容器内存上限 {limit}，建议预留至少一倍写时复制空间")
    for name, capacity in (("used_memory", maximum), ("used_memory_rss", limit)):
        if name not in fields or int(fields[name]) >= capacity * 0.9:
            alerts.append(f"{name}={fields.get(name, 'unknown')}/{capacity}")
    return alerts


def host_metrics(path):
    disk = shutil.disk_usage(path)
    fs = os.statvfs(path)
    memory = {line.split(":")[0]: int(line.split()[1])
              for line in Path("/proc/meminfo").read_text().splitlines() if line.strip()}
    thp = Path("/sys/kernel/mm/transparent_hugepage/enabled")
    return {
        "disk_percent": 100 - disk.free * 100 / disk.total,
        "inode_percent": 100 - fs.f_favail * 100 / fs.f_files if fs.f_files else 0,
        "memory_percent": 100 - memory["MemAvailable"] * 100 / memory["MemTotal"],
        "overcommit_memory": Path("/proc/sys/vm/overcommit_memory").read_text().strip(),
        "thp": thp.read_text().strip() if thp.exists() else "unsupported",
    }


def check(server):
    metrics = host_metrics(server["data"])
    print(json.dumps({**server, **metrics}, default=str, ensure_ascii=False))
    alerts = [f"{name}={metrics[name]:.1f}%" for name in ("disk_percent", "inode_percent", "memory_percent")
              if metrics[name] >= 90]
    if metrics["overcommit_memory"] != "1":
        alerts.append("建议评估 vm.overcommit_memory=1")
    if "[always]" in metrics["thp"]:
        alerts.append("建议评估 thp=never")
    if server["restarts"] >= 3:
        alerts.append(f"restarts={server['restarts']}")
    if server["oom"]:
        alerts.append("oom=true")
    if server["state"] != "running" or server["health"] == "unhealthy":
        alerts.append(f"state={server['state']} health={server['health']}")
    if server["state"] == "running":
        info = cli(server["id"], "INFO", "persistence", "memory", timeout=15).decode()
        alerts.extend(redis_alerts(info, server["memory"]))
    return alerts


def export_rdb(cid, stream):
    cli(cid, "--rdb", "-", stdout=stream, timeout=600)


def verify_rdb(image, stream):
    docker("run", "--rm", "--network", "none", "--user", "redis", "--entrypoint", "sh",
           "-i", image, "-ec", "cat > /tmp/dump.rdb; redis-check-rdb /tmp/dump.rdb",
           stdin=stream, timeout=600)


def backup(server, output):
    output.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if output.exists():
        raise FileExistsError(output)
    # 同目录临时文件通过校验后再发布，避免失败或并发执行覆盖已有快照。
    with tempfile.TemporaryDirectory(dir=output.parent) as work:
        temp = Path(work) / "dump.rdb"
        with temp.open("w+b") as stream:
            export_rdb(server["id"], stream)
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            verify_rdb(server["image"], stream)
        os.link(temp, output)
    print(f"已校验 RDB 快照 {output}")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    commands.add_parser("backup").add_argument("--output", type=Path)
    args = parser.parse_args()
    server = inspect_redis()
    if args.command == "check":
        alerts = check(server)
        for alert in alerts:
            print(alert, file=sys.stderr)
        return int(bool(alerts))
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup(server, args.output or Path("backups/redis") / f"{stamp}.rdb")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
        sys.exit(f"Redis 操作失败：{exc}")
