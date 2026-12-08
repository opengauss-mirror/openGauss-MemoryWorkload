# Phase 1.5 验收记录

M0 未放行。以下区分本地合成测试与真实环境验证。未执行的门槛不计入通过。

## 2-T0 · 兼容基准

原始版本 `92fa71b5f42a8a6a62794c7492da64899a799133`，macOS / Python 3.11。
[生成方法、归档与逐文件校验和](../memory_bench_platform/tests/fixtures/flywheel_phase1/README.md)。
生成器 1 passed，运行 `PYTHONPATH=memory_bench_platform python3.11 -m pytest -q memory_bench_platform/tests/test_flywheel_{phase1_compat,e2e}.py`，14 passed。
四组 CLI 归档搬迁后与冻结字节一致，五类 schema、晋升后基线读取、脱敏及变更质量分数的篡改拒绝均通过。
快照采用语义哈希，纯 JSON 空白变化不改变哈希。上述耗时为合成输入，不能代表真实收益。
