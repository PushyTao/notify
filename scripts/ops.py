"""长虹宿主机运维工具，在 compose.yaml 所在目录执行。"""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

if __package__:
    from . import backup, redis_ops
else:
    import backup
    import redis_ops


docker = redis_ops.docker
FAILURES = (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error, subprocess.SubprocessError)


def configuration(**kwargs):
    return json.loads(docker("compose", "config", "--format", "json", **kwargs))["services"]


def redis_log_hints(lines):
    patterns = {
        "AOF 损坏迹象，请先冷备检查，参见 docs/redis.md": r"bad file format|invalid .*aof|aof.*corrupt|redis-check-aof",
        "磁盘可能已满，请检查 df -h 和 df -i": r"no space left|short write",
        "数据目录权限异常": r"permission denied",
        "内存分配失败": r"cannot allocate memory|out of memory",
    }
    return "，".join(hint for hint, pattern in patterns.items() if re.search(pattern, lines, re.I))


def container_issues(name, state, restarts, log):
    issues = []
    status = state["Status"]
    health_status = state.get("Health", {}).get("Status", "none")
    if status != "running":
        if name not in ("init-data", "migrate") or status != "exited" or state["ExitCode"]:
            issues.append(f"{name} 状态 {status} 退出码 {state['ExitCode']}")
    elif health_status not in ("none", "healthy"):
        issues.append(f"{name} {health_status}")
    if state["OOMKilled"]:
        issues.append(f"{name} OOM")
    if restarts >= 3:
        issues.append(f"{name} 已重启 {restarts} 次")
    if log["Type"] == "json-file" and log["Config"].get("max-size", "-1") in ("-1", "0", ""):
        issues.append(f"{name} 日志没有大小限制")
    return issues


def inspect_service(name):
    ids = docker("compose", "ps", "-aq", name).decode().split()
    if not ids:
        return [f"{name} 未创建"]
    issues = []
    for cid in ids:
        fmt = "{{.RestartCount}}\n{{json .State}}\n{{json .HostConfig.LogConfig}}"
        restarts, state, log = docker("inspect", "--format", fmt, cid).decode().splitlines()
        state, log = json.loads(state), json.loads(log)
        print(name, state["Status"], state.get("Health", {}).get("Status", "-"),
              "重启", restarts, "日志", log["Type"], log["Config"].get("max-size", "-"),
              log["Config"].get("max-file", "-"))
        issues.extend(container_issues(name, state, int(restarts), log))
    return issues


def monitor_issues(app):
    uri = (app / "notify.db").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        row = db.execute("SELECT value FROM monitor_state WHERE key='snapshot'").fetchone()
    if not row:
        return ["监控还未生成快照"]
    data = json.loads(row[0])
    known = {"redis", "postgres", "dtk", "worker", "persistence", "queue", "authors", "backup"}
    issues = ["监控异常 " + (key if key in known else "其他，请查管理后台") for key in data["issues"]]
    if not 0 <= time.time() - data["at"] < 120:
        issues.append("监控快照已过期")
    return issues


def health(monitor):
    route = "/healthz/monitor" if monitor else "/healthz"
    # 从 Web 容器内部探测，兼容自定义宿主机端口。上游故障可导致监控返回 503。
    probe = """
import sys, urllib.request, urllib.error
try:
    response = urllib.request.urlopen('http://127.0.0.1:8080' + sys.argv[1], timeout=5)
except urllib.error.HTTPError as exc:
    response = exc
print(response.read(4096).decode())
"""
    result = json.loads(docker("compose", "exec", "-T", "web", "python", "-c", probe, route,
                               stderr=subprocess.PIPE, timeout=15))
    if monitor and result.get("fresh") is True:
        if not result.get("ok"):
            return "监控进程正常，存在业务或告警渠道异常"
    elif not result.get("ok") or monitor:
        raise RuntimeError(f"{route} 健康检查失败")
    return None


def diagnose():
    services = configuration()
    issues = []
    for name in services:
        try:
            issues.extend(inspect_service(name))
        except FAILURES:
            issues.append(f"无法获取 {name} 容器状态")
    for monitor in ([False, True] if "monitor" in services else [False]):
        try:
            warning = health(monitor)
            if warning:
                issues.append(warning)
        except FAILURES:
            issues.append("监控接口异常" if monitor else "Web 接口异常")
    if "monitor" in services:
        try:
            issues.extend(monitor_issues(backup.deployment()[0]))
        except FAILURES:
            issues.append("监控快照读取失败")
    if "redis" in services:
        try:
            lines = docker("compose", "logs", "--no-color", "--tail", "120", "redis",
                           stderr=subprocess.PIPE).decode(errors="replace")
            hint = redis_log_hints(lines)
            if hint:
                print("Redis 最近日志", hint)
            issues.extend(redis_ops.check(redis_ops.inspect_redis()))
        except FAILURES:
            issues.append("Redis 巡检失败")
    return issues


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("diagnose")
    upgrade = commands.add_parser("upgrade")
    upgrade.add_argument("--directory", type=Path, default=os.getenv("BACKUP_DIR", "backups/notify"))
    upgrade.add_argument("--keep-days", type=int, default=os.getenv("BACKUP_KEEP_DAYS", "7"))
    args = parser.parse_args()
    if args.command == "upgrade":
        if __package__:
            from . import ops_upgrade
        else:
            import ops_upgrade
        ops_upgrade.upgrade(args.directory, args.keep_days)
        return 0
    issues = diagnose()
    for issue in issues:
        print(issue, file=sys.stderr)
    if not issues:
        print("巡检通过")
    return int(bool(issues))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except FAILURES as exc:
        sys.exit(f"运维操作失败：{exc}")
