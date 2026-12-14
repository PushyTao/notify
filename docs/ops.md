# 宿主机运维

在存放实际 `compose.yaml`、`.env` 的 Linux 部署目录运行。需要管理员权限、Docker Compose v2 和 Python 3.9+，无需额外 Python 包。使用本机 Docker 引擎。以下以 `/home/yourname/changhong` 为例，请替换为实际部署目录。数据目录由 Compose 解析，可以与部署目录不同。

```bash
sudo -i
cd /home/yourname/changhong
umask 077
install -d -m 700 scripts
for file in redis_ops.py backup.py ops.py ops_upgrade.py; do
  curl -fL "https://raw.githubusercontent.com/PushyTao/notify/main/scripts/$file" -o "scripts/$file" || exit 1
done
python3 scripts/ops.py diagnose
```

如保留原文件名，执行前设置 `export COMPOSE_FILE=compose.full.yaml`，原部署有项目名覆盖时保留 `COMPOSE_PROJECT_NAME`。源码使用者可直接运行同版本的脚本。

## 一键诊断

`diagnose` 读取当前项目的实际容器状态、重启次数、内存耗尽标记和日志轮转配置。一次性初始化和迁移容器正常退出视为成功。Web 接口从容器内检查，兼容自定义端口。配置了 monitor 时检查监控接口和快照是否过期，具体业务告警请到管理后台查看。检测到问题时退出码非零。

完整采集版额外匹配最近 120 行 Redis 日志中的磁盘、权限、内存和 AOF 错误，再检查持久化状态与宿主机。工具不打印原始业务日志或容器环境变量。历史错误可能已经恢复，需结合容器当前状态判断。诊断不会重启服务，也不会执行修复。若确认因多段 AOF 损坏无法启动，按 [Redis 冷备和确认修复](redis.md) 操作。

日志轮转由 Docker 执行。输出中 `json-file 10m 3` 表示单个容器每份日志限制 10 MiB，最多保留 3 份。更新 YAML 中的日志配置后对应容器需要重建才生效。不要直接清空 Docker 管理的日志文件。

## 一键升级

仅用于已经运行的单文件镜像部署。先确认 `diagnose` 的输出和目标版本兼容性，安排维护窗口。升级和 [每日备份](backup.md) 使用相同的锁，避免并发。确保本机备份目录有足够空间，能访问镜像仓库。

```bash
cd /home/yourname/changhong
export BACKUP_DIR=/mnt/backup/changhong
flock -n .notify-maintenance.lock python3 scripts/ops.py upgrade
```

1. 检查原来的 web、worker 和模板中已有的 monitor 均在运行，使用同一镜像。旧模板没有 monitor 时不增加新服务。不会更新 YAML、密码、DTK、PostgreSQL 或 Redis。升级目标是当前 Compose 解析出的应用镜像，固定版本按原设置执行。需要换版本时，先核对发布说明，再更新 `.env` 的 `NOTIFY_IMAGE`。
2. 自动执行全量备份和校验。使用 `--directory`、`--keep-days` 或与备份命令相同的环境变量。记录输出的备份目录和 `notify-rollback:...` 本地镜像标签。备份或镜像拉取失败时不重建容器。
3. 拉取 web 使用的共享镜像，只重建应用服务，依赖服务保持原样。等待 Compose 健康检查，再从 Web 容器内请求 `/healthz`。有 monitor 时还要求 `/healthz/monitor` 返回新鲜快照。若监控仍有业务或外部依赖告警，脚本会提示继续排查。

## 升级失败和回滚

* 重建或健康检查失败时，先停止新版应用并比较 SQLite 架构和 `user_version`。未变化时尝试用保存的本地标签重建旧版，复查健康状态和运行中的镜像 ID。升级命令仍返回非零。脚本不改 `.env`，请在下次重建前把输出的本地回滚标签固定到 `NOTIFY_IMAGE`，或换成已知可用的原镜像版本。不要对仅在本地的回滚标签执行 pull。
* 架构或版本号变化时保留数据库、升级前备份和旧版标签，应用保持停止。不要强行让旧版写入新版数据库。先执行 `python3 scripts/backup.py verify 备份目录 --restore-test`，按照目标版本迁移说明评估向前修复，或在独立目录恢复原版本、核对数据再切换。自动回滚也可能因主机或 Docker 异常失败，务必用 `docker compose ps -a` 核对实际状态。
* 架构检查无法识别仅改变字段含义、加密格式等数据迁移。涉及此类改动的版本应按发布说明在独立实例验证升级和降级兼容性。工具不会自动覆盖升级后的数据库，也不会丢弃已产生的新任务。保存的回滚标签不会自动清理，确认版本稳定后按需归档。
