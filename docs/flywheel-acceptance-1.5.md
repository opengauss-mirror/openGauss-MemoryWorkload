# Phase 1.5 验收记录

M0 未放行。以下区分本地合成测试与真实环境验证。未执行的门槛不计入通过。

## 2-T0 · 兼容基准

原始版本 `92fa71b5f42a8a6a62794c7492da64899a799133`，macOS / Python 3.11。
[生成方法、归档与逐文件校验和](../memory_bench_platform/tests/fixtures/flywheel_phase1/README.md)。
生成器 1 passed，运行 `PYTHONPATH=memory_bench_platform python3.11 -m pytest -q memory_bench_platform/tests/test_flywheel_{phase1_compat,e2e}.py`，14 passed。
四组 CLI 归档搬迁后与冻结字节一致，五类 schema、晋升后基线读取、脱敏及变更质量分数的篡改拒绝均通过。
快照采用语义哈希，纯 JSON 空白变化不改变哈希。上述耗时为合成输入，不能代表真实收益。

## 1.5-T0 · 协议迁移（本地）

| 阶段 | 证据 | 拒绝示例 |
| --- | --- | --- |
| 部署前 | 硬件标签、数据、策略、每个服务限额、三种选择器、重置和探测命令 | 缺少资源或命令时汇总缺项 |
| 部署后 | 容器镜像与限制、版本、各副本有效模型、硬件 facts、重置起点 | 占位符、不同副本、仅有 YAML |
| 执行和归档 | 实际 judge、题集、评分覆盖、attempt、计时来源、运行后状态 | 缺少版本、状态、模型或资源时禁止晋升 |

参考 verify 在 effective_parameters 下返回按 JSON Pointer 选择的 provider、model、revision、settings 和同级 hosted。只输出公开标识与设置散列。托管版本不可观测时须明确返回 null 和 hosted=true，执行前策略须启用 allow_unrevisioned_models。协议示例为
`{"source":"verify","model_id":"deepseek-flash","revision":null,"revision_status":"model_revision_unverifiable"}`（摘录）。
新增键采用 execution-v2 依赖集合。报告文件和目标 memory/adapter 变化保留工作负载键，改变固定 agent/adapter、执行并发、评分提示或采集配置会换键。新增未分类模块拒绝运行。完整构建摘要独立存放在 records/build_identity.json。原基线保留，迁移后需要独立初始化。

本地使用 RecordingDocker 和 native_run 合成输入走到 build_snapshot。部署、实验和模型相关回归 132 通过、1 跳过。真实证据待 T3。

T0 模型、指纹、比较、基线及旧归档回归共 219 通过。

## 1.5-T1 · 适配器行为（本地）

RecordingDocker 子进程环境快照摘录。未设置其他声明项，两个预算的协议和策略均相同，compare 仅识别 memory/adapter-env 一项允许变更。改动固定 agent 的摘要后拒绝比较。凭据标记未进入上下文。

| OGMEM_COMPOSE_TOKEN_BUDGET | memory/adapter-env |
| --- | --- |
| 128000 | `ef244638f168d8c3a6bfce33354c9cf53a3691990ba11cc32bfafb9801150077` |
| 64000 | `ff001def0abbb4b4c2d2dd78c4bb67d0b12ba257c0c836fb37e68c217eafc209` |

行为、部署、上下文与兼容测试共 83 通过、1 跳过。真实子进程待 T3。

## 1.5-T2 · 183 实例隔离与重置

2026-12-08，独立 Docker，oGMemory `828978ecfa0c`、openGauss `b0bfe6dfe761`、BGE-M3 `11ec541ce0cf`，DeepSeek Flash。使用 docker compose 分别创建独立 r1、r2、r3 和 control，实际写入通过仓库 run_operation.py 的 ingest → flush → status → recall。两轮复用相同的两个 scope，使用不同标记。第三方对照始终保留自己的标记。原始计数和命中记录在 183 的 `/data0/fangt/control/proof.log`。此处验证脚本和实例替换的实际效果，平台自动编排另由 T3 验证。

| 轮次 | 向量行 / 账号 | AGFS 文件 / Chroma 文件 | usage / 待处理 | 召回 |
| --- | --- | --- | --- | --- |
| r1 写后 | 14 / 2 | 107 / 0 | 10 / 0 | 0 只命中 0，1 只命中 1 |
| r2 写前 | 0 / 0 | 0 / 0 | 0 / 0 | 两个旧标记均未命中 |
| r2 写后 | 14 / 2 | 117 / 0 | 12 / 0 | 2 只命中 2，3 只命中 3 |
| r3 写前 | 0 / 0 | 0 / 0 | 0 / 0 | 两个旧 scope 的召回均为空 |

三次空态摘要均为 `3766ee519f567cd0256f822ffb175fd9279c8650a32afa9585b1c81549863e8d`。
写后分别为 `24bff995e6a665c767d25f8eb01be56113c4119bbd62694bb96d2c4b69c7b3e2`、
`c85d43a2afcd6507fda5f08c1359ae1ca22ecf762f288863ce0ed0b27253bd6e`。
AGFS 使用 localfs，CacheFS 关闭，进程缓存随实例替换，Chroma 未启用。初版把 .outbox-done 的完成回执误判为待处理，修正后仅放行状态 DONE 的回执。已写实例再次执行 reset 被拒绝。
