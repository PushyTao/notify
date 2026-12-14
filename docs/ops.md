# 宿主机运维

在存放实际 `compose.yaml`、`.env` 的 Linux 部署目录运行。需要管理员权限、Docker Compose v2 和 Python 3.9+，无需额外 Python 包。使用本机 Docker 引擎。以下以 `/home/yourname/changhong` 为例，请替换为实际部署目录。数据目录由 Compose 解析，可以与部署目录不同。

```bash
sudo -i
cd /home/yourname/changhong
umask 077
install -d -m 700 scripts
for file in redis_ops.py backup.py ops.py; do
  curl -fL "https://raw.githubusercontent.com/PushyTao/notify/main/scripts/$file" -o "scripts/$file" || exit 1
done
python3 scripts/ops.py diagnose
```

如保留原文件名，执行前设置 `export COMPOSE_FILE=compose.full.yaml`，原部署有项目名覆盖时保留 `COMPOSE_PROJECT_NAME`。源码使用者可直接运行同版本的脚本。

## 一键诊断

`diagnose` 读取当前项目的实际容器状态、重启次数、内存耗尽标记和日志轮转配置。一次性初始化和迁移容器正常退出视为成功。Web 接口从容器内检查，兼容自定义端口。配置了 monitor 时检查监控接口和快照是否过期，具体业务告警请到管理后台查看。检测到问题时退出码非零。

完整采集版额外匹配最近 120 行 Redis 日志中的磁盘、权限、内存和 AOF 错误，再检查持久化状态与宿主机。工具不打印原始业务日志或容器环境变量。历史错误可能已经恢复，需结合容器当前状态判断。诊断不会重启服务，也不会执行修复。若确认因多段 AOF 损坏无法启动，按 [Redis 冷备和确认修复](redis.md) 操作。

日志轮转由 Docker 执行。输出中 `json-file 10m 3` 表示单个容器每份日志限制 10 MiB，最多保留 3 份。更新 YAML 中的日志配置后对应容器需要重建才生效。不要直接清空 Docker 管理的日志文件。
