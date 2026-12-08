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
