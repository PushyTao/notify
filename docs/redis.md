# 完整采集版 Redis 运维

适用于 [完整 Compose](../deploy/compose.full.yaml) 的本机 Linux 宿主机、Redis 8 和绑定到 `/data` 的专用目录。简版不需要这些步骤。工具从当前 Compose 项目查询容器、实际挂载路径、镜像 ID 和内存上限，在容器内使用已有密码。不要另传密码，也不要使用远程 Docker 上下文。

## 安装和首次检查

使用能访问 Docker 和数据目录的管理员账户。在部署目录执行，保留原来的 `.env`、Compose 文件名和项目名。下面假设配置是 `/data/changhong/compose.yaml`。如果使用另一个文件，先设置 `export COMPOSE_FILE=/实际路径/compose.full.yaml`，定时任务也要设置。源码部署可直接使用同版本脚本。

```bash
sudo -i
cd /data/changhong
python3 --version  # Python 3.9 或更新版本，无需 pip
docker compose version
docker compose ps -a redis
install -d -m 700 scripts
curl -fL https://raw.githubusercontent.com/PushyTao/notify/main/scripts/redis_ops.py -o scripts/redis_ops.py
chmod 700 scripts/redis_ops.py
python3 scripts/redis_ops.py check
```

`check` 只读。标准输出给出宿主机和容器指标，标准错误列出风险，有风险或检查失败时返回非零。即使容器无法启动，也检查挂载盘空间、inode、宿主机内存和容器状态。先处理以下问题。

* 使用率达到 90% 时检查 `df -h /data/changhong/dtk/redis`、`df -i /data/changhong/dtk/redis` 和 `free -h`。使用自定义路径时替换为输出的 data 目录。为快照、AOF 重写和离线修复预留空间。不要删除 AOF 分段或清空队列。
* `restarts` 是当前容器的 Docker 累计重启次数，达到 3 次或发现 OOM 就告警。重建容器后计数重置。用 `docker compose logs --tail 100 redis` 和 `docker stats --no-stream` 区分磁盘、内存、权限与文件损坏。重启次数本身不能证明 AOF 损坏。
* 运行中的实例检查加载状态、AOF 是否启用、最近 AOF 写入与重写、RDB 后台保存，以及 Redis 数据内存和进程 RSS。容量使用达到 90% 需处理。若 Redis 尚可读，优先在线导出以保留内存中的更新。
* 建议保留 `maxmemory 320mb`，容器上限 768m，给进程本身及 fork 后的写时复制留空间。上限小于两倍 maxmemory 会告警。扩大上限前核对物理内存和其他服务峰值。保持原有 `volatile-lru` 策略，没有可淘汰的带过期时间的键时仍可能拒绝写入。
* 检查 `sysctl vm.overcommit_memory` 和 `cat /sys/kernel/mm/transparent_hugepage/enabled`。前者不为 1 或后者选中 `[always]` 时提示评估。主机内存充足时可评估使用 `vm.overcommit_memory=1` 减少后台保存时 fork 失败，使用 `transparent_hugepage=never` 减少写时复制开销。它们影响整机，先记录原值，按发行版配置 sysctl 和内核启动参数，重启后复查。脚本不会修改系统参数。

## 在线备份和定时任务

```bash
cd /data/changhong
python3 scripts/redis_ops.py backup
python3 scripts/redis_ops.py backup --output "/mnt/backup/redis-$(date +%Y%m%d-%H%M%S).rdb"
```

每次使用 `redis-cli --rdb` 导出单个时间点的完整快照，会引起一次同步和额外的内存、磁盘开销。独立无网络容器用同一版本的 `redis-check-rdb` 校验后才发布文件。目标文件系统需支持硬链接，已有文件不会覆盖。默认保存到当前目录的 `backups/redis/时间戳.rdb`。这份备份不含之后的写入，也不含 AOF。将备份加密后另存到异机，保护好权限。

首次手动验证通过后，使用 `sudo crontab -e` 加入以下任务，按本机实际路径调整。确保 cron 邮件或外部监控能够接收标准错误。已有每日全量备份时省略第二行，避免重复生成快照。

```cron
*/5 * * * * cd /data/changhong && /usr/bin/python3 scripts/redis_ops.py check >/dev/null
15 2 * * * cd /data/changhong && /usr/bin/python3 scripts/redis_ops.py backup
```

单独执行的备份不自动清理。定期检查剩余空间并按需归档。不要将修复命令加入定时任务。

## 多段 AOF 导致无法启动

先检查最近日志。仅在 Redis 已退出或反复重启，且日志明确指向 AOF 加载失败时使用。运行中的实例会被拒绝，避免丢失尚未落盘的任务。确保没有其他容器或自动化任务使用该目录，维护期间暂停其他部署操作。工具只操作当前项目的 Redis，依赖服务会在 Redis 恢复后重新连接。若有外部写入方，应在维护窗口暂停并记录先前运行状态。

```bash
cd /data/changhong
docker compose ps -a
docker compose logs --tail 100 redis
python3 scripts/redis_ops.py check
python3 scripts/redis_ops.py repair --backup-dir /mnt/backup/redis-repair
```

1. 使用管理员交互终端。省略 `--backup-dir` 时默认保存在当前目录的 `backups/redis-repair` 下。备份盘至少留出两份数据的空间，数据盘还要容纳待替换的分段。若为重启循环，先输入 `STOP` 停止 Redis。退出、取消和复查失败时留意实际容器状态。
2. 脚本复制整个 Redis 目录到独立目录 `data/`，计算并核对 SHA-256，生成 `sha256.json`。这里保留的是可能损坏的原始数据，不能视为已验证能启动的快照。工作副本单独复制，检查容器仅挂载副本。
3. 查看 `redis-check-aof appendonly.aof.manifest` 的结果。只有最后一个增量段可明确截断时才会给出文件名和丢失字节数。截断会丢失最后一个可读位置之后的全部命令，包括可能仍能恢复的排队任务。若损失范围不可接受，直接回车取消，Redis 保持停止。正常文件、缺失分段、基础 RDB 损坏、非末段损坏等情况请保留冷备并从其他快照评估恢复，不要逐段尝试截断。
4. 输入 `REPAIR` 后，脚本只在工作副本上运行 `--fix`，重新检查整套 AOF，核对源数据与备份未变，再原子替换受损分段。原容器启动后复查健康、持久化和内存状态。即使复查失败也不要重复截断，先检查日志，原始冷备仍在。
5. 检查所有服务和业务队列。对于维护前手工暂停的写入方，只恢复原来在运行的服务。使用 `docker compose ps -a` 核对采集 API、采集 Worker 和通知 Worker，确认任务没有遗漏或重复后再补做一次在线快照。

### 隔离演练

开发机先准备本地 `redis:8-alpine` 镜像，在源码目录运行以下测试。测试启动随机项目名、无网络、临时数据目录的 Redis。它会生成模拟队列数据、导出并重新加载 RDB，在增量 AOF 末尾追加四个坏字节，分别验证取消、确认、重启和读回，再移除测试容器。Linux 需使用能访问临时挂载文件的账户。

```bash
TEST_REDIS_DOCKER=1 python3 -m pytest -q tests/test_redis_ops.py
```
