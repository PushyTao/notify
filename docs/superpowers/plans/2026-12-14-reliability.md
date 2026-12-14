# 长虹 P0 至 P3 Implementation Plan

> **For agentic workers:** Use superpowers:subagent-driven-development or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** 在单机系统上恢复漏采、定位失败并支持日常阅读和维护。
**Architecture:** 独立监控进程和宿主机运维工具，共享 SQLite 记录状态，后台操作复用 FastAPI 鉴权。
**Tech Stack:** Python 3.12、SQLite、FastAPI、Jinja、Compose。
**Spec:** ../specs/2026-12-14-reliability-design.md

## Global Constraints
保留已有数据和配置。新增外部调用显式开启。所有步骤先针对失败场景写测试，再实现、验证、按功能中文提交。

- [ ] P0 在 app/monitor.py 中采样并通过 /healthz/monitor 返回无隐私的状态。模拟中断、连续三次失败、发送失败、重启和恢复。分别提交监控和告警。
- [ ] P0 在 scripts/redis_ops.py 验证损坏副本的保护与备份，在 app/dtk_tasks.py 验证超时续查，在 app/replay.py 验证范围边界、重复补抓和投递。
- [ ] P1 在监控中增加到期提醒、健康报告、后台概览。验证空数据和时区边界。处理模型与身份故障切换、备份校验及错误分级。
- [ ] P2 在记录及邮件模板、独立财经分析和报告模块中完成观点汇总、关键词、历史走势、全文筛选和通知偏好。验证跨订阅隔离和无行情的历史记录。
- [ ] P3 在运维脚本和后台增加版本检查、升级回退、资源告警、诊断、日志、用量、审计、导出及备用通知。使用临时数据，避免操作生产实例。
- [ ] 汇总运行 python -m pytest -q 和 node --test，校验 Compose 与升级文档，逐项检查提交范围。
