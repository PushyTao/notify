"""在完整部署的 compose.yaml 所在目录运行，详见 docs/redis.md。"""

import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time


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
           '{{.HostConfig.Memory}} {{with index .State "Health"}}{{.Status}}{{else}}none{{end}} '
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
        "inode_percent": (100 - fs.f_favail * 100 / fs.f_files
                          if fs.f_files and 0 <= fs.f_favail <= fs.f_files else None),
        "memory_percent": 100 - memory["MemAvailable"] * 100 / memory["MemTotal"],
        "overcommit_memory": Path("/proc/sys/vm/overcommit_memory").read_text().strip(),
        "thp": thp.read_text().strip() if thp.exists() else "unsupported",
    }


def check(server):
    metrics = host_metrics(server["data"])
    print(json.dumps({**server, **metrics}, default=str, ensure_ascii=False))
    alerts = [f"{name}={metrics[name]:.1f}%" for name in ("disk_percent", "inode_percent", "memory_percent")
              if metrics[name] is not None and metrics[name] >= 90]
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


def file_hashes(root):
    hashes = {}
    for path in root.rglob("*"):
        if path.is_symlink() or (not path.is_dir() and
                                 (not path.is_file() or path.stat().st_nlink != 1)):
            raise RuntimeError(f"拒绝链接或特殊文件 {path}")
        if path.is_file():
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            hashes[path.relative_to(root).as_posix()] = digest.hexdigest()
    return hashes


def require_stopped(server):
    current = inspect_redis()
    if current["id"] != server["id"] or current["state"] != "exited":
        raise RuntimeError("Redis 未停止或容器已变更")


def check_aof(image, directory, fix=False):
    # 仅向无网络的工具容器挂载工作副本。redis-check-aof 检查时也会以读写方式打开文件。
    return docker("run", "--rm", "--network", "none", "--cap-drop", "ALL",
                  "--cap-add", "DAC_OVERRIDE", "-i",
                  "--mount", f"type=bind,src={directory},dst=/data", "--workdir", "/data",
                  "--entrypoint", "redis-check-aof", image, *(["--fix"] if fix else []),
                  "appendonly.aof.manifest", input=b"y\n" if fix else b"",
                  stderr=subprocess.STDOUT, timeout=900)


def repair_copy(image, directory):
    try:
        check_aof(image, directory)
    except subprocess.CalledProcessError as exc:
        report = exc.stdout.decode(errors="replace")
    else:
        raise RuntimeError("AOF 校验正常，未修改数据")
    print(report)
    matches = re.findall(r"AOF analyzed: filename=(appendonly\.aof\.\d+\.incr\.aof), "
                         r"size=(\d+), ok_up_to=(\d+), .*?diff=([1-9]\d*)", report)
    manifest = (directory / "appendonly.aof.manifest").read_text()
    active = re.findall(r"^file (\S+) seq \d+ type i\b", manifest, re.M)
    if len(matches) != 1 or not active or active[-1] != matches[0][0]:
        raise RuntimeError("无法确认仅最后一段增量 AOF 受损，请人工处理")
    name, size, valid, loss = matches[0]
    target = directory / name
    if target.stat().st_size != int(size) or int(valid) + int(loss) != int(size):
        raise RuntimeError("AOF 长度不一致")
    if input(f"截断 {name} 将丢失末尾 {loss} 字节，可能丢失任务。输入 REPAIR 确认并启动 Redis：") != "REPAIR":
        raise RuntimeError("已取消，Redis 保持停止")
    check_aof(image, directory, fix=True)
    check_aof(image, directory)
    if target.stat().st_size != int(valid):
        raise RuntimeError("修复后 AOF 长度异常")
    return target


def repair(server, backups):
    if not sys.stdin.isatty():
        raise RuntimeError("修复仅允许在交互终端执行")
    if server["state"] == "restarting":
        if input("输入 STOP 停止反复重启的 Redis 并进行冷备份：") != "STOP":
            raise RuntimeError("已取消")
        docker("stop", server["id"])
    elif server["state"] != "exited":
        raise RuntimeError(f"Redis 状态为 {server['state']}，拒绝修复")
    require_stopped(server)
    data = server["data"].resolve()
    if backups.resolve().is_relative_to(data):
        raise RuntimeError("备份目录不能位于 Redis 数据目录内")
    backups.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(dir=backups, prefix=time.strftime("%Y%m%d-%H%M%S-"))).resolve()
    hashes = file_hashes(data)
    snapshot = shutil.copytree(data, folder / "data", symlinks=True)
    if not hashes or file_hashes(snapshot) != hashes:
        raise RuntimeError("冷备份校验失败")
    (folder / "sha256.json").write_text(json.dumps(hashes, indent=2))
    print(f"原始冷备份已校验 {folder}")
    with tempfile.TemporaryDirectory(dir=folder) as work:
        staged = shutil.copytree(snapshot / "appendonlydir", Path(work) / "appendonlydir")
        repaired = repair_copy(server["image"], staged)
        require_stopped(server)
        if file_hashes(data) != hashes or file_hashes(snapshot) != hashes:
            raise RuntimeError("源文件或备份已变更，放弃替换")
        destination = data / "appendonlydir" / repaired.name
        owner = destination.stat()
        with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
            replacement = shutil.copy2(repaired, Path(temp) / repaired.name)
            if hasattr(os, "chown"):
                os.chown(replacement, owner.st_uid, owner.st_gid)
            with replacement.open("r+b") as stream:
                os.fsync(stream.fileno())
            require_stopped(server)
            os.replace(replacement, destination)
    docker("start", server["id"])
    for _ in range(60):
        current = inspect_redis()
        if current["id"] != server["id"] or current["state"] != "running":
            break
        if current["health"] == "healthy":
            info = cli(current["id"], "INFO", "persistence", "memory").decode()
            if not redis_alerts(info, current["memory"]):
                print("Redis 已启动，健康检查和持久化复查通过")
                return
            print("复查发现风险", *redis_alerts(info, current["memory"]), file=sys.stderr)
            break
        time.sleep(2)
    raise RuntimeError(f"已替换受损分段，但复查未通过。保留冷备份 {folder} 并检查日志")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    commands.add_parser("backup").add_argument("--output", type=Path)
    commands.add_parser("repair").add_argument("--backup-dir", type=Path, default=Path("backups/redis-repair"))
    args = parser.parse_args()
    server = inspect_redis()
    if args.command == "repair":
        repair(server, args.backup_dir)
        return 0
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
