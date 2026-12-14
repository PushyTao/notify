"""只更新长虹应用镜像，保持 DTK、PostgreSQL、Redis 和用户配置不变。"""

from contextlib import closing
import os
import sqlite3
import uuid

if __package__:
    from . import ops
else:
    import ops

backup = ops.backup
configuration = ops.configuration
docker = ops.docker


def schema(folder):
    uri = (folder / "notify.db").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        version = db.execute("PRAGMA user_version").fetchone()
        objects = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()
        return version, objects


def current_image(names):
    images = set()
    for name in names:
        ids = docker("compose", "ps", "-q", name).decode().split()
        if len(ids) != 1:
            raise RuntimeError(f"升级前需要一个运行中的 {name} 容器")
        images.add(docker("inspect", "--format", "{{.Image}}", ids[0]).decode().strip())
    if len(images) != 1:
        raise RuntimeError("长虹应用容器未使用同一版本，请先核对部署")
    return images.pop()


def pull():
    docker("compose", "pull", "web", timeout=1800)


def deploy(names, image=None):
    env = dict(os.environ, NOTIFY_IMAGE=image) if image else os.environ
    docker("compose", "up", "-d", "--no-deps", "--pull", "never", "--no-build",
           "--force-recreate", "--wait", "--wait-timeout", "240", *names, env=env, timeout=600)
    ops.health(False)
    if "monitor" in names:
        warning = ops.health(True)
        if warning:
            print(warning)


def rollback_tag():
    return "notify-rollback:" + uuid.uuid4().hex[:12]


def upgrade(directory, days):
    services = configuration()
    names = ["web", "worker"]
    if "monitor" in services:
        names.append("monitor")
    if "build" in services["web"] or len({services[n]["image"] for n in names}) != 1:
        raise RuntimeError("升级仅支持同一镜像的长虹 Compose 部署")
    old = current_image(names)
    app, full = backup.deployment()
    snapshot = backup.run(app, directory, days, full)
    print("升级前备份", snapshot)
    tag = rollback_tag()
    override = configuration(env=dict(os.environ, NOTIFY_IMAGE=tag))
    if not all(override[n]["image"] == tag for n in names):
        raise RuntimeError("模板未支持 NOTIFY_IMAGE，无法保证回滚，升级中止")
    docker("tag", old, tag)
    print("原版镜像", tag)
    pull()
    expected = docker("image", "inspect", "--format", "{{.Id}}", services["web"]["image"]).decode().strip()
    try:
        deploy(names)
        if current_image(names) != expected:
            raise RuntimeError("重建后的应用镜像与目标版本不一致")
    except (KeyboardInterrupt, *ops.FAILURES) as failure:
        # 先阻止新应用继续迁移或写数据，再决定是否可切回旧版本。
        docker("compose", "stop", *names, timeout=180)
        if schema(app) != schema(snapshot):
            raise RuntimeError(f"SQLite 架构已变，应用已停。保留现有数据，按 {snapshot} 评估恢复") from failure
        deploy(names, tag)
        if current_image(names) != old:
            raise RuntimeError("回滚镜像核对失败，请检查容器")
        raise RuntimeError(f"升级失败，已回滚到 {tag}。请在 .env 固定 NOTIFY_IMAGE 后再重建") from failure
    print("升级及应用健康检查通过", expected)
