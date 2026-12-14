# 长虹监控与告警

新版三份 Compose 模板都增加了独立的 `monitor` 服务，只依赖目录初始化。每 30 秒采样，监控与 Worker 使用同一份长虹数据库。完整版还会在内部网络只读查询 Redis 的队列、AOF 和 RDB 状态，以及 PostgreSQL 的排队和执行任务。独立 DTK 和第三方部署无法直接读取外部数据库，只检查配置的自部署服务就绪状态与长虹实际处理记录。

## 已有完整采集版升级

先备份原配置和数据库。在原 YAML 的 `services:` 下与 `web:` 同级增加 [完整模板](../deploy/compose.full.yaml) 中完整的 `monitor:` 段，保留自己的密钥、目录、镜像和端口。简版使用 [简版模板](../deploy/compose.image.yaml) 的对应段。升级旧模板时同时检查新增的后台进程。推送发布新镜像后再执行以下操作。

```bash
docker compose config --quiet
docker compose pull init-data web worker monitor
docker compose up -d --no-deps --wait web worker monitor
docker compose ps monitor
curl -i http://127.0.0.1:8888/healthz/monitor
```

首次启动可能需要等待一分钟。容器自身的健康检查只看采样心跳。外部监控可访问 `/healthz/monitor`，故障或超过 120 秒无采样时返回 503，正常返回 200，不提供账号、邮件和上游地址。保留原 `/healthz` 用于 Web 存活检查。整机停机、磁盘无法写入或 SMTP 失效时，建议另外用异机探测该地址。

## 启用告警

先在后台「设置」验证 SMTP，填写独立的管理员收件地址并启用故障与恢复邮件。告警默认关闭。持续的同一类异常只通知一次，恢复后再发一次，状态跨重启保存。发送失败约五分钟后重试，可以在设置页查看失败状态。

- Worker 无心跳 90 秒、DTK 未就绪、Redis 或 PostgreSQL 异常、持久化失败会告警。
- 队列深度达到 20 或最早任务等待超过 5 分钟时提示积压。数据库和 Redis 可能暂时不一致，分别检查两项，不要直接清空队列。
- 采集连续失败 3 次，或者距上次成功检查超过检查周期的 3 倍且超过 15 分钟时提醒。博主没有发布新视频本身不会触发告警。
- 转写、总结和邮件按近 24 小时的任务处理结果统计连续失败。升级前没有事件时间的旧任务不会补计入当日统计。
