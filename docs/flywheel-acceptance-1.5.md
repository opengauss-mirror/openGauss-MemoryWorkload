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

## 1.5-T3 · 183 单轮 LoCoMo small

按本次范围只测一个 small，不作 E0。数据 SHA-256 为 `85ef7d7bbf41c0a40105030d1ef075ccd64d14c295daba1ff73e3d3a573141d8`。1 个会话，4 次写入，50 题中 35 题参与评分。双会话版本的生成方法和独立保留集见[操作指南](optimization-flywheel-phase1.md)。

| 组件 | 实测身份 |
| --- | --- |
| OpenClaw | 2026.6.9，`32998cafc0f046ff8179c479fcb602fed16055dbb7a3d82d047e6dc04f466844` |
| oGMemory | dev-9eeeb069880acc9da38cea79623821d5f1687922，`828978ecfa0c90f4bf2d41118b472f120eee3a85fc56be498f5ec31df603a181` |
| openGauss | 0328，`b0bfe6dfe76100a614b6790c9a6e11fdcc85284e9cb6349c2dd13b7277a33867` |
| Embedding | BAAI/bge-m3，TEI 1.9.3，1024 维，float32，cls，原轮记录的 pytorch_model.bin SHA-256 为 `b5e0ce3470abf5ef3831aa1bd5553b486803e83251590ab7ff35a117cf6aad38` |
| Agent、记忆抽取、Judge | deepseek-flash，预声明 D1。三项均记录 model_revision_unverifiable，不能证明托管模型权重不变 |

服务各 8 CPU / 16 GiB，独立 TEI 为 32 CPU / 48 GiB。机器为 aarch64，CPU part 0xd02，256 逻辑 CPU，1006 GiB 内存。所有远程工件位于 `/data0/fangt`。模板及脚本不包含密钥，原始 run、日志、运行时配置不共享。

### 原始失败与修复

- `ogmemory-flywheel-20261208T040210301592Z` 在部署时退出，OpenClaw 非 root 用户不能写入默认状态目录。改用容器私有临时目录。
- `experiment-5ddfda4b78c14120-1-ogmemory-openclaw` 为无效运行。4 次 flush 仅 1 次成功，另外 3 次返回 HTTP 200 但语义为 DEGRADED。运行后状态未能核实。镜像实际日志显示 extraction_mode=fast，配置层级不匹配，故新增专用配置并用 OgMemConfig 复核 memory.extraction.mode。
- 此轮计分 33/35，2 题的 Judge 返回无法解析。对其中 1 题重放同一评分请求，256 token 时 finish_reason=length 且 JSON 不完整，2048 上限下实际用 270 token，finish_reason=stop 且解析成功。复测设 MEMORY_BENCH_JUDGE_MAX_TOKENS=2048。未替换或补记失败轮的任何评分。

### 原单轮测量（TEI 权重来源未核实）

实验 `ogmemory-flywheel-20261208T040957326877Z`，run `experiment-070fcfb9b8254e8e-1-ogmemory-openclaw`。在 183 的 `/data0/fangt/project` 按[操作指南](optimization-flywheel-phase1.md)执行单轮命令。实验清单和 run 分别在 runs/experiments/ 和 runs/ 下。8 个编排阶段全部 completed，含清理。1 次 attempt 完成，无系统或未知失败。原生报告 partial 表示 1 道错题，valid=true，82 次步骤尝试全部通过，实际 score=34/35（97.14%），覆盖 35/35。唯一错题为 conv-26-q7（类别 2）。

| step_timing | 有效样本 | 成功率 | p50 | p95 |
| --- | ---: | ---: | ---: | ---: |
| memory:flush | 4 | 100% | 33,279 ms | 104,244.95 ms |
| memory:recall | 35 | 100% | 450 ms | 525.6 ms |

四次 flush 分别为 27,807、35,814、30,744、116,321 ms。第四段出现原生工具调用协议错误，服务通过 JSON 回退完成抽取。只有四个观测值，不能把 p95 外推至全量。该轮只启用 step_timing。未启用 profiling，不据此判断 CPU 瓶颈。

设备上的 WriteAPI 日志确认 eager。初态与 T2 一致，结束状态摘要 `b2c51cecbc0d5642cf7112a7c17bd6a5d820807488266aab9781937bb1127b8a`。真实 128000 预算摘要与 T1 一致。预声明策略 SHA-256 为 `7e9be8b537bd4429fb85a582f24e2ad4a611b4fd537d6aeb2c65d1617d0ff940`，协议为 `5718db84d29651966e4f1cbf4ebba6e56dfe28bd8e17a33f86638ed2a5f7053d`，variant 为 `ad747d2b923ae9664cbb72cd2c92bca315c4f78bcd97b2413715947c5fd5b9c6`。

原生归档明确记录上游没有正式 release tag，原始快照的 benchmark_version 为空。仅在有此项证据、实现摘要及运行时模型来源时，提取器使用带前缀的归档 Skill 版本 skill-0.1.0。原始测量与快照未改动。在 183 的 `/data0/fangt/verification/runs/experiment-070fcfb9b8254e8e-1-ogmemory-openclaw` 副本重新执行 analyze-run，复算键为 `locomo-b7730960e04a0f8f`。build_snapshot 与落盘结果相等，_controlled 为 true，control_gaps 为空。原始和复算协议、计时与评分逐项相同。共享输出中未检出配置凭据。后续批次须使用同一版代码重新采样，此轮不用于注册、校准或晋升。

### PR #44 复核

183 上 TEI 1.9.3 的路由进程实际映射了 `onnx/model.onnx_data`。原核验读取的是同一镜像中的 `pytorch_model.bin`，旧快照的受控标记不能证明实际加载的权重。保留原始归档，不追改协议或评分。修复后两次独立读取的 ONNX 文件集摘要均为 `e9b1ed164c118425d1ac96e0360ca7763efb2f5772a9829375e696a6e47c2a59`。

在 183 上使用相同配置重测，保留两轮独立归档。

- `experiment-cae60464b04f465d-1-ogmemory-openclaw` 的 OpenClaw 在请求模型时发生 IPv6 连接错误 EADDRNOTAVAIL，评分覆盖 14/35。该轮无效，服务日志已归档。
- `experiment-864c1ed35e174e64-1-ogmemory-openclaw` 在 `/data0/fangt/pr44-retest-AeqNo5` 完成所有 8 个编排阶段，82 个执行步骤全部成功，评分覆盖 35/35，答对 34 题。运行前后 ONNX 摘要、镜像 ID、32 CPU 和 48 GiB 限额一致，3 份服务日志权限均为 0600。离线构建的快照与落盘内容相同。
- 复测的原生评估有效，但运行时查询 LoCoMo 上游标签超时，版本解析状态为 `resolution_failed`，因此 `benchmark_version` 为空，`_controlled` 返回 false。事后查询返回 0 个标签，未回填运行记录。该轮不用于受控基线或晋升。

183 上将新回归用例放到 `d4da3c6` 后复现 7 个失败场景。修复版专项测试 22 项通过，涵盖权重文件选择、运行条件变化、首轮失败后换实例的日志归档、显式拒绝策略重放和旧归档兼容。故障注入和多轮编排使用模拟 Docker，单轮复测使用实际容器。相同范围扩大回归，原版 1117 项通过，修复版 1123 项通过。两版均跳过 1 项，两项部署 CLI 集成测试失败，失败用例一致。

### 回归与放行

2-T0 `21fa2ad`，1.5-T0 `55baed1`，T1 `a9a9872`，T2 `736c38b`。原 T3 单轮仅保留功能与评分结果。飞轮、部署、profiling_experiment、oGMemory 及新测试合计 1117 通过、1 跳过、2 失败。两项 test_deployment_cli_integration.py 用例均在原始 `92fa71b` 独立副本复现，模拟子进程只返回 0 且未生成运行归档。另跑快照、指纹与旧归档 100 通过，参考配置 6 通过。未放宽归档要求。

T4 真实 A/A 与 T5 待验收。单轮无法满足交错 A/A、E0 注册、候选比较或晋升要求。M0 未放行。
