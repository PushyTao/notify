# 每日备份和恢复验证

适用于单份 Compose 文件部署的简版和完整采集版。在存放 `compose.yaml` 的 Linux 主机目录中运行。以下命令假设部署在 `/home/yourname/changhong`，数据在 `/data/changhong`。请替换为实际绝对路径。脚本从 Docker Compose 解析 Web 的实际绑定目录，包括 `.env` 的 `CHANGHONG_DATA_DIR` 覆盖值。

## 一次性安装

使用能读取应用目录、运行 Docker 的管理员账户。需要 Python 3.9+ 和 Docker Compose v2。使用源码时直接使用同一版本的两个脚本。已下载过的脚本请先保留原版本。

```bash
sudo -i
cd /home/yourname/changhong
umask 077
install -d -m 700 scripts
for file in redis_ops.py backup.py; do
  curl -fL "https://raw.githubusercontent.com/PushyTao/notify/main/scripts/$file" -o "scripts/$file" || exit 1
done
export CHANGHONG_DATA_DIR=/data/changhong
export BACKUP_DIR=/mnt/backup/changhong
export BACKUP_KEEP_DAYS=7
docker compose config --quiet
python3 scripts/backup.py run
```

若 YAML 保留下载时的文件名，执行前设置 `export COMPOSE_FILE=compose.full.yaml`，定时任务同步设置。仅支持单份部署文件，避免遗漏覆盖配置。使用系统环境变量提供密钥时需另行安全保存，脚本只复制原 YAML 和同目录的 `.env`。不得把备份目录放到业务容器挂载目录或公开目录中。检查目标盘已经挂载，空间足够，权限限制在管理员。

## 每日自动执行

首次手动成功后执行 `sudo crontab -e`，按宿主机时区每天 02:15 运行。保留 `CHANGHONG_DATA_DIR` 与生产配置一致，使 Compose 无法解析时也能标记失败。预先确认 `command -v flock` 和 Python 路径。服务器应配置 cron 邮件或独立的失败监控。

```cron
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
CHANGHONG_DATA_DIR=/data/changhong
BACKUP_DIR=/mnt/backup/changhong
BACKUP_KEEP_DAYS=7
15 2 * * * cd /home/yourname/changhong && flock -n .notify-maintenance.lock /usr/bin/python3 scripts/backup.py run
```

* 也可使用 `python3 scripts/backup.py run --directory /mnt/backup/changhong --keep-days 14`。命令行优先，其次是进程环境变量，默认保存在部署目录的 `backups/notify`，保留 7 天。备份变量不会从 Compose 的 `.env` 自动导入。
* 简版包含 SQLite 在线快照 `notify.db`、`compose.yaml`、可选的 `.env` 和 `manifest.json`。完整版另含 PostgreSQL 自定义格式 `dtk.dump` 和 [Redis 一致性快照](redis.md) `redis.rdb`。不包含可重新下载的模型、媒体缓存或镜像，也不备份部署外的 DTK。每个数据库有自己的快照时间，跨数据库没有统一事务。需要严格对齐时，在维护窗口暂停写入方，保持 PostgreSQL、Redis 运行，备份后恢复原先运行的写入方。
* 所有文件先写入临时目录，通过 SHA-256、SQLite 完整性及核心表、PostgreSQL 全量解码和 RDB 校验后，再发布为 `notify-日期-时间-随机值`。成功后按目录修改时间清理超期、格式和散列符合本工具清单的备份，失败不清理旧备份。单独的 Redis 快照和修复前冷备不参与清理。
* 应用数据目录中的 `backup-status.json` 记录尝试时间、上次成功时间和失败标记。启用 monitor 并配置告警渠道后，失败或超过 36 小时未成功会触发告警。未执行过脚本、路径无法确定或磁盘不可写时状态文件可能无法更新，需关注 cron 退出码和错误输出。
* 配置包含密码和加密密钥。离机备份应加密并限制访问。SHA-256 用于发现损坏，不能证明来源可信。只验证自己生成的备份。保存对应版本的 Redis 和 TimescaleDB 镜像，清单记录的是本机镜像 ID。

## 恢复演练

把以下目录替换为脚本最后输出的完整备份目录。验证和演练都不写入生产数据库。

```bash
cd /home/yourname/changhong
SET=/mnt/backup/changhong/notify-20261214-021500-12345678
python3 scripts/backup.py verify "$SET"
python3 scripts/backup.py verify "$SET" --restore-test
```

建议每周和升级前执行第二条验证命令。它会打开 SQLite 快照检查数据库和设置表。完整版会额外启动本机原镜像的无网络临时容器，创建独立 TimescaleDB 实例，使用 `timescaledb_pre_restore()`、`pg_restore --exit-on-error` 和 `timescaledb_post_restore()` 实际还原，并加载 Redis 快照检查 PING 和 DBSIZE。演练需要 Docker 存储空间，结束后清理临时容器和临时卷。若换主机，先在可信原主机用 `docker image save` 导出对应镜像，在新主机 `docker image load`。工具仅验证可恢复性，不会覆盖任何生产数据库。

实际恢复应在隔离目录和新实例中先验证业务记录。保留原应用数据目录、任务队列和配置，不要把 SQLite 旧 WAL 文件和新主库混用。Redis 启用 AOF 时不能通过覆盖 `dump.rdb` 来替换现有 AOF。恢复到空实例时先仅加载 RDB，再生成 AOF 并重启验证。切换前核对订阅、待处理任务和已发送记录，避免新旧服务同时运行或重复发送。
