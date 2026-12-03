# 性能优化飞轮第一阶段：Run 对比、团队基线与结构化结论设计

状态：架构方向已确认，待实施。2026-12-02 修订质量门槛、实验协议、必需指标及晋升条件；本文为修订后的第一阶段行为契约。

## 1. 背景与目标

平台已覆盖 `deploy → run → analyze`，但分析结果只供人阅读：无法机器判定"这次比上次好还是差"，也没有可追溯的"当前最好结果"。性能优化因此无法形成"诊断 → 改动 → 受控验证 → 判定 → 沉淀"的飞轮。

第一阶段只建飞轮的判定底座，后续调参（第二阶段）和自动搜索/代码级优化（第三阶段）都依赖它：

1. **指标快照**：把一次 run 的质量与性能指标归一为语言无关的 `metric_snapshot.json`。
2. **Run 对比**：`memory-bench compare` 对两组 run（或两次 experiment）做可比性检查、质量门槛和带置信区间的性能判定。
3. **团队基线注册表**：只存快照、指纹及判定策略，可提交进 git 共享；常规晋升须通过质量、可靠性、性能和新候选确认实验。
4. **结构化结论**：`findings.json` 把瓶颈候选、回归、提升等结论变成后续环节可消费的格式。

主路径：`experiment` / `run --deployment`（含 `--profiling-config`）产生的平台原生 run。性能为主指标，质量为门槛。

## 2. 目标、非目标与反目标

目标：

- 对同一负载/环境下的两组 run 给出可复核的判定：`improved` / `regressed` / `mixed` / `inconclusive` / `quality_regression` / `incomparable` / `invalid`。
- 判定可从归档离线重算，结果确定（固定随机种子）。
- 团队成员在不同的同规格机器上对同一基线判定；基线文件不含任何原始业务数据。
- `experiment` 支持重复运行并可在结束时自动对比基线。

非目标（第一阶段不做）：

- 自动调参、按 finding 自动发起实验、Skill `tunables` 声明（第二阶段）。
- locomo_test 外部 runner timing（`timing_report.json`）与多用户回放报告的快照提取（第二步，以新增提取器方式接入）。
- 发版自动回归、CI 集成、告警。
- production replay 的跨 run 请求配对（其 request ID 含本轮 `run_id` 哈希，见 §3）。

反目标（即使能跑也算失败）：

- 质量超出预先声明的容忍度回退，或质量证据不足时，仍给出可晋升的提升结论。原始延迟点值可展示，但不能代替门槛判定。
- 把缺失指标当作 0，或在不可比的 run 之间给出结论。
- 单次或未隔离状态的重复 run 被标为充分重复证据；仅按运行次数宣称统计显著。
- 基线或 findings 中出现原始请求/回答/记忆内容、凭据、私有 endpoint 或身份。
- 在平台核心中加入 benchmark/agent/backend 特判。

## 3. 现状与约束

- **experiment 归档**：`profiling_experiment.run_experiment()` 写 `runs/experiments/<deployment>-<ts>/experiment.json`（`schema: profiling-experiment/1`），其中 `suite_dir` 指向 `runs/<deployment>-*/suite_summary.json`；`combinations[]` 每项含 `combination`（组合 id）、`memory_instance`、`run_id`、`status`，以及可选的 `warmup`、`gateway_pool`、`return_code`、`error_type`。每个组合 run 在子进程 `run` 内（无部署上下文）和 `experiment` 中各被 `analyze_run()` 分析一次。YAML `experiment:` 段由 `deployment_config.ExperimentOptions` 建模，目前只有 `fresh`、`cleanup_owned_deployment`；`run_experiment()` 只接受 `cleanup_owned_deployment` 关键字参数。
- **部署上下文不在 run 归档中**：`run.json.config` 只含 `data_path`（本机绝对路径）、`memory_integration`、`memory_plugin_id`、`version_overrides`、`profiling`，原生路径额外写入并发设置。部署 YAML 哈希 `config_sha256`、渲染后各配置文件哈希 `config_hashes`、镜像 `image_ids` 只在 `<cwd>` 下的部署状态中，`undeploy` 后消失；`config_sha256` 只哈希 YAML 本身，`deploy --memory-config/--agent-config` 覆盖不改变它。
- **版本**：`run.json.version_selection` 只覆盖 benchmark 与 agent，且 `agent_version` 是按 manifest 策略解析的版本，不是实际部署镜像；记忆后端版本没有记录。
- **模型模式**：原生 run 不记录 `model_mode`（`profiling_analysis._model_mode` 返回 `unavailable`），只有 replay/多用户配置写入；trace 模式见 `records/trace_runtime_summary.json` 的 `mode`。
- **硬件**：`hardware_profile` 是自由文本 `--hardware-profile`，`run_deployment` 不传，部署 run 中恒为 null；`RunRecord.environment` 未填充。
- **质量来源**：`reports/summary.json`、`reports/case_results.json`（每行 `case_id`、`passed`、`label` 等）、`reports/analysis.json`（`primary_score`、`evaluation_coverage`、`run_validity`、`case_graded`）。LoCoMo 的 `case_id` 跨 run 稳定，可逐题配对。
- **性能来源一：profiling**：`reports/profiling_analysis.json`（`schema: profiling-analysis/1`）含 `overall`（ingest/drain/recall 的 count、success_rate、qps、p50/p95/p99、window_ms）、`phases`、`hardware`、`bottleneck_candidates`（带 `confidence: supported|hypothesis`）、`trace.validity`、`model_mode`。逐请求原始耗时在 `profiling_client_events.jsonl`（原生）或 `request_events.jsonl`（回放），经 `profiling_archive.load_client_events()` 读取。
- **重要约束**：原生 workflow 中阶段交替出现（例如 LoCoMo 多样本的 ingest/recall 轮流进行）时，`workflow.py` 会 `mark_phase_unavailable` 并停止采集，`best_effort` 下 profiling 指标缺失；外部 runner（非 replay）同样标记 `phase_boundary_unavailable`。因此 LoCoMo 部署 run 常常**没有** profiling 阶段延迟。
- **性能来源二：step 耗时**：`records/step_results.json` 中每个 `StepResultRecord` 有 `duration_ms`、`status`、`attempt`，`records/steps.json` 给出 step 的 operator 类型。原生 run 总会有它，可作为后备延迟来源（按 operator/action 聚合：memory ingest、memory recall、agent、judge）。
- **质量指标不全是二值**：LoCoMo 为 `accuracy`（`passed` 二值）；BEAM 为 `primary_metric: mean_category_score`，judge 给连续分数（`judge_handlers.apply_primary_metric`），其 `passed` 仅表示满分。
- **依赖**：项目依赖不含 numpy/scipy；`jsonschema` 已是依赖。
- `runs/` 被 gitignore；`experiment` 以调用方 `cwd` 为根写 `runs/`。

## 4. 方案选择

| 做法 | 优点 | 代价/风险 |
|---|---|---|
| A. 扩展现有模块（在 `analyze_run` 末尾写快照，扩展 `_candidate`） | 改动最少 | `result_analysis.py` 已约 1 100 行且含 LoCoMo/official_small 特判；第二步接外部 runner 时继续堆分支 |
| **B. 独立评估层子包 `memory_bench_platform/flywheel/`（选用）** | 边界清晰；只读归档报告；按来源注册提取器，后续阶段在此扩展；格式有 JSON schema | 代码量略多；报告格式变化时需同步提取器 |
| C. 做成 `skills/analysis/` Skill | 形式上"核心更薄" | 对比/基线/晋升对所有 benchmark 通用，属于核心；`experiment` 与 promote 需绕道调用 Skill 脚本 |

选用 B（用户确认）。统计部分纯 Python 实现，不引入新依赖（实现者决定，见 §9）。

## 5. 设计

### 5.1 模块布局

```text
memory_bench_platform/memory_bench_platform/flywheel/
  __init__.py
  snapshot.py     # 提取器注册、快照构建、指纹
  stats.py        # run 级质量非劣效、性能 bootstrap、McNemar 辅助诊断、确定性抽样
  compare.py      # 可比性检查、门槛、判定、compare 归档
  findings.py     # findings 生成（单 run / 跨 run）
  baseline.py     # 注册表读写、key 计算、晋升门槛
  report.py       # compare_report.html、run_report 结论区片段
memory_bench_platform/schemas/
  deployment-context.schema.json
  metric-snapshot.schema.json
  compare-result.schema.json
  findings.schema.json
  baseline.schema.json
```

既有文件改动：`deployment_config.py`（硬件标签、实验协议、重复与 reset/probe 声明）、`deployment_run.py`（执行逐轮准备、写部署上下文）、`profiling_experiment.py`（重复、attempt 清单与自动对比）、`result_analysis.py`（快照、findings 和结论区）、`cli.py`（run 初始化时冻结实际执行协议，compare/baseline/experiment 命令）。新增部署层 `deployment_context.py` 封装事实采集和稳定服务键转换，不把这些职责移入 flywheel。

新子包须加入根目录与 `memory_bench_platform/` 两份 `pyproject.toml` 的 `packages`。`flywheel` 只读取归档文件，不 import `result_analysis` 的私有函数；`result_analysis.analyze_run()` 在写完 `analysis.json` 后调用 `flywheel` 生成快照和单 run findings。

### 5.2 部署上下文 `records/deployment_context.json`（`schema: deployment-context/1`）

`run_deployment()` 在启动每个组合的子进程之前预建 run 的 `records/`，写入部署上下文与准备结果。原生 run 在构建实际 Cases/Steps 和 judge 配置之后、执行 workload 之前，补齐题集、评分和测量协议并原子冻结 context（`protocol_status: frozen`）。尚未冻结的 context 只支持描述性报告。两步都必须早于首次 `analyze_run`；后续分析不得修改它或读取 live deployment state。

```json
{
  "schema": "deployment-context/1",
  "deployment": "…", "combination": "…", "memory_instance": "…",
  "deployment_config_sha256": "…",
  "config_hashes": {"<service>": "<渲染后配置文件 sha256>"},
  "image_ids": {"<service>": "sha256:…"},
  "topology": {"agent": "openclaw", "memory": "ogmemory", "agent_replicas": 1, "gateway_pool": null,
               "vector": null, "graph": null, "mock": null},
  "execution": {"qa_concurrency": 1, "judge_concurrency": 1, "sample_concurrency": 1},
  "dataset_sha256": "…",
  "model_mode": "real-model | replay-zero-delay | replay-with-delay | mock-fixed",
  "protocol_status": "planned | frozen",
  "protocol": { "…": "固定条件，见 §5.2.2" },
  "preparation_result": {"state_verified": true, "state_digest": "…", "round": 1},
  "hardware": { …见 §5.2.1… }
}
```

- 内容取自部署状态与 YAML `Combination`；`config_hashes` 用部署状态中**渲染后**的文件哈希，因此包含 `--memory-config/--agent-config` 覆盖的效果（设计者决定）。
- 状态中的配置哈希以绝对路径为键、镜像以容器 ID 为键；归档须转换为 `<逻辑服务>/<配置键>` 与逻辑服务名，仅保留当前组合相关项。不得直接复制路径、容器 ID 或配置正文。
- 被测系统"版本"以 `image_ids`（镜像 digest）为准，`run.json.version_selection` 中可用的版本号一并带入；记忆后端没有版本号时只用镜像 digest（设计者决定）。
- `model_mode`：`off/capture` 记为 `real-model`，回放保留对应模式；组合使用 mock 服务时记 `mock-fixed`。mock 只用于功能验证，不允许常规晋升；回放结论限定于实际模拟范围。
- `dataset_sha256` 对 `data_path` 指向的文件（或目录内文件按相对路径排序后）计算，避免依赖本机绝对路径。
- 非部署 run（普通 `run`）没有此文件：快照中相应字段为 `null`，`variant` 差异显示为 `unknown`；这类 run 仍可 compare，但不能晋升基线（§5.6）。

#### 5.2.1 硬件身份

采用"声明标签 + 自动采集核对"（用户确认）：

- 部署 YAML 顶层新增可选字段 `hardware_profile: <label>`（`DeploymentConfig`，标签格式与现有 id 规则一致，例如 `kunpeng920-64c-256g`）。`run_deployment()` 把它写入部署上下文，并以 `--hardware-profile` 传给子进程 `run`，使 `run.json.hardware_profile` 也有值。
- 同时自动采集运行主机事实写入部署上下文 `hardware.facts`：CPU 型号、逻辑核数、内存总量（按 GiB 取整）、架构（`platform.machine()`）、操作系统（`platform.system()`）。Linux 读 `/proc/cpuinfo`、`/proc/meminfo`，macOS 用 `sysctl`；取不到的项为 `null`。不采集主机名、IP、序列号等身份信息。
- 部署上下文中的形状：`"hardware": {"profile": "<label> | null", "facts": {"cpu_model": …, "logical_cpus": …, "memory_gib": …, "arch": …, "os": …}}`。
- **`workload` 指纹只含 `hardware.profile` 标签**，因此进入基线 key；同规格的机器共享一份基线，规格不同的机器各自有基线。
- **核对**：compare 时两侧（含基线快照）标签相同但 `facts` 中非 null 项不一致 → `incomparable`，原因 `hardware_facts_mismatch`，列出差异项。
- 标签为 null 的 run 可以 compare（此时两侧 `facts` 必须一致，否则 `incomparable`），但**不能晋升基线**，`compare --against-baseline` 也会提示需要声明 `hardware_profile`。

#### 5.2.2 固定实验协议与状态准备

`protocol` 是 workload 的组成部分；规范化内容哈希记为 `protocol_sha256`。不包含 round、run_id、时间戳和每轮执行结果，避免重复运行产生不同 key。至少归档以下固定条件，敏感配置只存解析后白名单值或哈希：

| 条件 | 必须记录的内容 |
|---|---|
| 执行负载 | entrypoint、实际预期评分题集的 SHA-256、benchmark/Skill 实现哈希、有效并发 |
| 质量 | `quality_capability`（scored、performance_only、unknown）、主指标、聚合协议版本/实现哈希、judge 模型身份、评分模板与参数哈希 |
| 模型控制项 | agent/记忆依赖的模型角色、provider 类别、model ID、可得的 revision、有效参数哈希；不保存 endpoint、凭据。无法核对有效配置时标 `unverified` |
| 资源 | 各相关服务的 CPU/内存限额与 NUMA 设置，不能只核对宿主机总量 |
| 测量 | 采集配置哈希、计时契约/提取器版本、允许的来源、预热规则、retry/timeout 规则 |
| 状态 | `state_policy`、准备命令/配置哈希、预期 seed/state digest |
| 允许的变化 | `optimization_target` 对应的逻辑服务集合，默认只允许 memory 服务的版本/镜像/配置哈希变化 |

模型身份只保存逻辑名称（允许 organization/model）与版本/内容哈希，不得复制本地模型的绝对文件路径。模型与评分控制项属于固定条件，即使位于被优化 memory 配置内也不能随 variant 静默改变。第一阶段使用部署声明和来源适配器对实际解析配置做核对；无法提取、无法验证的控制项保持 unknown/unverified，仅允许探索性比较，不建设 tunables 框架。不同硬件资源预算的比较应明确另建协议，不称为同条件优化。

新增 `ExperimentOptions.state_policy`，取值如下；为兼容旧 YAML 默认 `carry_over`：

- `reset_each_run`：每个组合、每轮在 warmup 前执行新增的 `Preparation.reset_before_run`；命令必须返回成功与不含业务内容的 state digest。必要的 seed/readiness 由该准备命令完成，不能假设部署时的 preparation 会每轮重跑。失败保留为该轮 system_failure。
- `read_only_seeded`：先用新增的 `Preparation.state_probe` 核对已准备状态，执行只读 workload，结束后再次 probe；无 digest、digest 不符或实际存在写入行为则不可作为受控重复证据。
- `carry_over`：允许沿用现有行为并报告逐轮点值，但不把这些轮次当作受控重复证据，不允许常规晋升。

reset/probe 沿用 `PreparationStep` 的 target/command/timeout 声明。归档只存成功状态、哈希和计数，不复制命令输出正文。当前代码只在 run 前做 warmup，seed/readiness 在 deploy 阶段执行；实现本节是新增工作，不能靠添加 repeat 循环代替。

state digest 表示逻辑初始数据/seed 身份，不以含可变索引布局或缓存的磁盘镜像哈希冒充同一逻辑状态。执行完成后的 probe、failure_kind 和状态核实结果由父进程写入既有 `run.json.environment.experiment_evidence` 与 suite attempt，再重新分析该 run；它们不修改已冻结的 protocol/context。子进程首次分析时最终证据尚缺，应标未决；只有最终证据齐全的快照才能参与晋升。相同已完成归档的重算必须稳定，不能把执行中证据补齐误认为离线漂移。

本阶段质量推断范围固定为同一已声明 benchmark 题集的重复运行，不外推到未测业务分布。跨机器事实一致仍不保证噪声一致；报告保留主机事实和重复波动，确认实验限定其所测环境。

### 5.3 指标快照 `reports/metric_snapshot.json`（`schema: metric-snapshot/1`）

```json
{
  "schema": "metric-snapshot/1",
  "run_id": "…",
  "created_from": {"extractor_version": "snapshot/1", "files": {"run.json": "…", "reports/analysis.json": "…", "records/deployment_context.json": "…"}},
  "fingerprint": {
    "workload": {"benchmark_id": "locomo", "benchmark_version": "…", "dataset_sha256": "…",
                 "hardware_profile": "kunpeng920-64c-256g", "model_mode": "real-model", "memory_integration": "backend_direct",
                 "execution": {"qa_concurrency": 1, "judge_concurrency": 1, "sample_concurrency": 1},
                 "topology": {"agent": "openclaw", "memory": "ogmemory", "agent_replicas": 1},
                 "profiling_phases": ["ingest", "drain", "recall"], "protocol_sha256": "…"},
    "variant": {"versions": {"openclaw": "…"}, "image_ids": {"agent_x": "sha256:…", "memory_x": "sha256:…"},
                "deployment_config_sha256": "…", "config_hashes": {"memory_x": "…"}}
  },
  "protocol": { "…": "规范化固定条件，与 protocol_sha256 对应" },
  "execution": {"started_at": "…UTC…", "ended_at": "…UTC…", "failure_kind": null, "state_verified": true, "declared_policy_sha256": "…"},
  "hardware": {"profile": "kunpeng920-64c-256g", "facts": {"cpu_model": "…", "logical_cpus": 64, "memory_gib": 256, "arch": "aarch64", "os": "Linux"}},
  "validity": {"valid": true, "excluded_reason": null},
  "quality": {"capability": "scored", "primary_metric": "accuracy", "score_kind": "binary | continuous",
              "primary_score": 0.51, "case_total": 35, "case_graded": 35, "evaluation_coverage": 1.0,
              "expected_case_set_sha256": "…", "aggregation": {"id": "…", "version": "…", "implementation_sha256": "…"},
              "cases": {"conv-26-q1": 1, "conv-26-q2": 0}, "groups": {"conv-26-q1": {"sample": "…", "category": "…"}}},
  "performance": {
    "source": "profiling | step_timing | unavailable",
    "metrics": {
      "recall": {"count": 35, "success_rate": 1.0, "qps": 2.1, "p50_ms": 310, "p95_ms": 820, "p99_ms": 1100,
                 "samples_ms": [ … ], "samples_truncated": false}
    }
  },
  "resources": {"cpu_mean_pct": …, "mem_used_peak_mb": …},
  "extractors": [{"id": "quality", "state": "completed"},
                 {"id": "profiling", "state": "unavailable", "reason": "phase_boundary_unavailable"},
                 {"id": "step_timing", "state": "completed"}]
}
```

要点：

- **指纹分两层**。`workload` 决定"是否可比"，必须完全一致；`variant` 是被优化对象（被测系统版本、各类配置哈希），允许不同，差异在 compare 报告中列出。被测系统版本**不**进入 `workload`，否则新版本无法与基线比较、也测不出回归。
- 指纹字段全部来自 `run.json` 与 `records/deployment_context.json`（§5.2），不读取 `<cwd>` 下的部署状态，因此 `undeploy` 之后或在别的机器上重算结果相同。
- `created_from.files` 记录所有实际使用的归档输入文件及 SHA-256，包括 case_results、steps/step_results、阶段事件和 client events；缺失文件显式记 null。提取器版本也参与来源记录，不能只哈希 analysis/profiling 两份摘要。快照顶层保存 protocol 和 hardware facts，使基线不依赖原始 run 也能核对固定条件。
- **性能来源优先级**：`profiling`（`trace.validity` 无关，只要 `overall` 存在且有逐请求事件）> `step_timing` > `unavailable`。`step_timing` 指标键名为 `step:<operator_kind>:<action>`（例如 `step:memory:recall`、`step:agent:run`），与 profiling 的 `ingest/drain/recall` 不混用；两侧来源不同时视为不可比（§5.4）。
- **样本保留**：为 bootstrap 保留每个指标的逐请求耗时 `samples_ms`，上限 10 000 个；超过时用以 `run_id + metric` 为种子的确定性抽样并置 `samples_truncated: true`。只保留数值，不保留 request ID。
- `quality.cases` 为配对键 → 该题分数（未评分的题不出现）。`score_kind=binary`（主指标为 `accuracy`）时取 `passed` 的 0/1；`continuous`（例如 BEAM 的 `mean_category_score`）时取 judge 的 `score`，**不**用 `passed`（设计者决定）。配对键由质量提取器决定：原生 benchmark 用 `case_id`。键本身不得含原始文本；若某 benchmark 的 `case_id` 可能含业务内容，提取器改用其 SHA-256。
- 质量提取器保存匿名 sample/category 分组与聚合协议，按归档契约复核 primary_score；BEAM 必须保持 sample → category → overall 的实际权重，不能用所有题直接平均替代。聚合定义由 benchmark manifest/既有评分协议声明（mean 或固定顺序的分组 mean），通用提取器按受限声明执行，声明只允许有序 mean reductions：例如 BEAM 依次按 (sample,category)、category、全局求 mean；不按 benchmark_id 分支，也不加载归档中任意代码；无法复核时质量证据不可用。
- execution 从 run.json 与最终 experiment_evidence 提取 UTC 起止时间、故障分类、状态核实结果和策略预声明哈希；新 run 使用含时区的 UTC 时间，旧归档的无时区时间不能靠当前机器时区猜测。必要元数据缺失保持 null。它支持只靠不可变快照验证新候选时间及受控状态，不需要回查原 run。
- 性能样本保留失败请求和重试，不能只统计成功者。step timing 每个终结 attempt 是一个观测，skipped/pending/running 不计；保留有限非负 duration，成功率覆盖全部终结 attempt。其语义是 attempt 延迟，不冒充包含所有重试的逻辑请求总延迟。
- `performance_only` 必须由执行协议明确声明；protocol.quality.correctness_checks 保存至少一项 id/metric/operator/threshold 声明，snapshot.quality.correctness_checks 保存对应 id/state/observed/reason，state 为 passed/failed/unavailable；空 cases 或质量提取失败本身不能推出 not_applicable。
- 任一提取器失败不让 `analyze-run` 失败，而是记 `state: failed|unavailable` 与原因；缺失字段为 `null`，绝不填 0。

### 5.4 Run 对比 `memory-bench compare`

命令形态：

```bash
memory-bench compare --baseline <run-dir|experiment-dir> [...] --candidate <run-dir|experiment-dir> [...]
memory-bench compare --against-baseline --candidate <run-dir|experiment-dir> [...] [--baseline-dir DIR]
memory-bench compare --against-baseline --candidate <fresh-experiment-dir> --confirm-of <discovery-compare-dir>
```

- 每侧可给 1..N 个 run 或 experiment 目录。按 experiment → suites → combinations 展开，以 combination 分组；普通 run 无组合时视为单一组。读取 experiment 中完整 attempts 清单，不能只发现成功 run。相同 run_id/快照重复传入只计一次，同 ID 内容不同报输入错误；仅一侧存在的组合不能丢弃。
- `--against-baseline` 按候选的 `workload` 指纹计算 key，从注册表取基线快照。
- 输入 run 若缺 `metric_snapshot.json`，compare 先就地生成（等价于只跑快照部分，不重跑 `analyze-run`）。

#### 5.4.1 判定策略先于候选测量固定

每个组合持有 `comparison_policy`，与实验固定条件分开保存；其规范化哈希为 `policy_sha256`。基线注册时固定该策略，后续 discovery/confirmation 必须沿用。多组合比较在每个 combinations 项保存其 comparison_policy/policy_sha256/baseline_key；顶层策略仅是所有组合相同时的摘要，不同时为 null，不能用一个全局策略覆盖不同 key。参数变化可做探索性报告，但不能晋升到采用另一策略的基线；重置策略必须显式 force 并写 reason。

| 参数 | 默认或约束 |
|---|---|
| `quality_margin` | 0.01，归一化主指标的绝对差，允许损失 1 个百分点；不是相对 1% |
| `alpha` | 0.05；质量使用单侧 95% 下界与上界；性能使用双侧 95% CI |
| `min_coverage` | 0.95，用于报告数据缺口；低于门槛不等于已证明质量回退 |
| `min_effect` | 0.05，主指标相对提升的实际意义阈值 |
| `guardrail_margin` | 0.05，所有必需延迟指标允许的最大相对变差 |
| `min_request_success` / `max_success_drop` | 0.99 / 0.01，必需指标的绝对成功率下限及相对基线的最大百分点下降 |
| `max_system_failure_rate` | 0.0，常规晋升不接受任何被测系统运行失败 |
| `min_runs` / `bootstrap_iterations` | 默认每侧 3 个完整受控 run，min_runs 不得小于 3 / 2 000 次 |

`required_metrics` 为必须有证据且通过非退化保护的指标集合，`primary_metrics` 为其中用于宣称优化的子集。使用实际键名，如 `recall.p95_ms` 或 `step:memory:recall.p95_ms`。来源一旦确定不能混用。

- 从 `experiment.required_metrics/primary_metrics`、CLI `--required-metric/--primary-metric` 或已有 baseline policy 读取，CLI 可重复；primary 非空且须为 required 的子集，全部为记忆相关指标。agent/judge 只作诊断。
- 初建策略时仅给 primary，则 required 默认等于 primary；若已有策略，不允许根据本次采集结果删减集合。没有任何声明时仍可展示所有可得指标，但组合只能 `inconclusive: missing_metric_policy`。
- 声明必须在候选 workload 执行前写入 context 的 `declared_policy_sha256`，或由 experiment 引用已有 baseline policy。对执行后才通过 CLI 选择指标/放宽门槛的比较，记录 `policy_predeclared: false`，仅供探索。
- 任一侧任一参与 run 缺必需指标、样本或成功率，记 `inconclusive: missing_required_metrics`，列出缺口，不取交集缩小验收范围。额外指标可用交集作展示。

#### 5.4.2 比较流程与质量非劣效门槛

1. **输入完整性与故障分类。** 清点每侧 `planned/attempted/completed` 和 run；attempted 从开始本轮准备起算，reset 失败不能从分母消失。每个 attempt 分类为 `completed / harness_failure / system_failure / unknown_failure`，只能从已归档的受控错误类型分类。数据损坏、judge 不可用等测量故障可以不参与数值计算，但仍保留在 excluded_runs 与分母中；服务崩溃、写入/召回失败、被测操作超时、reset/probe 失败属于 system_failure。无法可靠分类记 unknown_failure，不推测为工具故障。
2. **可比性。** 数值输入的 workload/protocol、质量聚合协议及性能来源必须一致，硬件事实按 §5.2.1 核对；每侧 variant 必须一致，两侧只允许声明 optimization_target 的变化。违反固定条件为 incomparable；完整性损坏或任一侧无可用 run 为 invalid。旧归档缺控制条件时只展示探索性点值/限制，不可给出可晋升的 improved。
3. **可靠性门槛。** `system_failure / attempted` 超过策略阈值直接记 `regressed`。unknown_failure、未完成的计划轮次或未核实状态使门槛 inconclusive；即使剩余成功 run 很快，也不能晋升。工具故障不冒充性能回退，但数据不足只能 inconclusive。必需请求成功率须同时满足绝对下限与最大下降；缺失为 inconclusive。
4. **质量门槛。** `quality_gate` 取 `passed / regressed / inconclusive / not_applicable`，详细规则如下。regressed 对应组合 quality_regression；inconclusive 不产生组合 improved。只有协议声明 performance_only 且其正确性检查完整通过时才允许 not_applicable；空 cases、unknown capability、提取失败、无配对题均不能跳过质量门槛。
5. **必需指标完整性与性能判定。** 依 §5.4.1 与 §5.4.3；所有未通过的 gate 保存在结果，不因组合优先级隐藏原因。

质量统计明确针对**固定题集上多次完整运行的平均主指标**：

- 主指标差 `delta_quality = mean(candidate_run_scores) - mean(baseline_run_scores)`，越大越好，沿用各 benchmark 实际聚合权重；不以重复 run 的多数票替代主指标。
- 每个 run 必须覆盖相同预期题集，评分完整（coverage=1.0），primary_score 可由受信任来源适配器按已存分组/权重复核；每侧至少 min_runs 个完整、状态受控的 run。缺评分、低 coverage 或仅一次测量可以展示 observed score，但质量 gate 为 inconclusive，不能只对剩余题重算并通过。
- 在每侧独立重抽完整 run 的 primary_score，2 000 次，计算差值分布的 alpha / (1-alpha) 分位数，分别作为单侧下界 `lower_bound` 与上界 `upper_bound`，不称为一个双侧 95% CI。
- `lower_bound > -quality_margin` 才 passed；`upper_bound < -quality_margin` 为 regressed；其余 inconclusive。边界相等保持 inconclusive。所有原始分数、margin、方法版本和 RNG 种子归档。
- 该经验 bootstrap 的精度受独立 run 数与噪声限制，三次只是最低重复要求，不等于证明真实质量绝不下降。若分布退化则显式记录，结论仅限已测固定题集和模型条件，常规晋升仍须新候选确认。
- McNemar 可保留为 binary 单 run 配对诊断，不决定非劣效通过；连续分数不以符号检验代替主指标幅度。分组元数据使 BEAM 等指标可复核，但本阶段不对题目/会话总体作额外推断。

#### 5.4.3 性能、证据等级与组合汇总

- 对有证据的指标计算 p50/p95 相对差与双侧 95% percentile bootstrap CI（分位数线性插值）。多 run 时先抽 run，再在所抽 run 内抽耗时；抽样前按稳定 run ID 和事件顺序规范化。计数、QPS、成功率保留完整数据点值，截断样本只供延迟 CI；报告不得把保留的 10 000 个样本当作全部请求计数。
- 种子使用两侧分开、排序后的 run ID、metric、方法版本与 policy 哈希派生，不使用 Python hash()。源中只有单 run 时的请求级 CI 仅为描述性证据；carry_over 或协议未核实不能通过受控重复门槛。
- 主指标 `improved`：p95 相对差 CI 上界 < -min_effect；`regressed`：下界 > guardrail_margin；其余 inconclusive。必需延迟指标另有 guardrail：CI 上界 < guardrail_margin 才 passed，下界 > guardrail_margin 为 regressed，其余 inconclusive。基线分位数为 0、空样本或无法计算 CI 时为 inconclusive，不生成 NaN/Infinity。
- 组合 improved 必须质量 passed（或显式 not_applicable）、可靠性 passed、必需指标完整、所有 required guardrail passed，且至少一个 primary improved。有提升和明确性能回退为 mixed；有回退无提升为 regressed；质量回退优先 quality_regression；没有充分证据为 inconclusive。多主指标的 CI 为逐指标区间，不宣称组合具有95%总体置信度；新候选确认不等同于对无限次搜索控制总体错误率。
- `strength: indicative|moderate|replicated`：任一侧仅一次为 indicative；两侧均至少 min_runs 且固定条件、状态、完整性均核实时为 replicated；其他为 moderate。不再使用 significant 标签，统计结论由 CI/gates 给出。
- `total_verdict` 固定优先级：quality_regression → invalid → incomparable → mixed（含不同组合分别提升/回退）→ regressed → inconclusive（含缺组合/no_baseline/任一未决 gate）→ improved。仅所有已要求组合完成且通过时，total 才 improved。七种 verdict 不扩展；no_baseline 仅为组合级 lookup status，其 verdict 为 inconclusive。

#### 5.4.4 不可变输入与确认实验

输出目录 `runs/comparisons/<ts>-<short-hash>/` 必须自包含：

- `inputs/baseline/*.json`、`inputs/candidate/*.json` 保存所有实际用于判定的完整 metric snapshots（含 samples），并固定 attempt/exclusion 清单；使用注册表时按 key 分别复制为 `inputs/baseline_registry/<key>.json`；inputs.baseline_registry 以 key 映射每份 path/SHA-256，支持不同组合的独立基线。
- `compare.json`（compare-result/1）记录输入内容哈希、来源 run IDs、原注册表 SHA-256、workload/protocol/variant、完整 policy 及哈希、方法/平台版本、UTC started_at/completed_at、所有门槛、CI 和未决原因；数值重算只读归档内 inputs，不依赖原 run 目录或当前 baseline。文件路径必须位于本比较归档内，不接受绝对路径、URL、反斜杠或任何 .. 父目录段。
- `findings.json` 和 `compare_report.html` 给出质量、可靠性、必需指标、variant 差异、证据角色与限制。需要引用的单 run findings 复制到 inputs/evidence/，路径和哈希登记在 inputs.evidence；不能跨到原 run 目录引用。日后 history 删样本不影响旧比较重算。

默认比较角色为 discovery。`--confirm-of` 创建 confirmation 时，把 discovery 的 compare.json 及其 manifest 列出的不可变输入一并复制到 inputs/discovery/，不复制未知文件；confirmation_of.path 指向该副本，避免归档外路径。确认比较必须引用 discovery 中已固定的 baseline 输入、registry SHA、policy、协议和候选 variant；候选为 discovery 完成之后启动的全新 run，每组至少 min_runs，run ID 不得重叠。不能改变目标、指标、门槛或被测配置再称为确认。可复用同一不可变基线快照，报告必须说明这是**新候选重复确认**，不是基线侧也重新采样的独立 A/B 实验；共享基线的噪声与跨机漂移仍是限制。后续自动搜索不能把反复改参数的试验伪装成 confirmation。

compare CLI 提供 `--quality-margin/--min-coverage/--alpha/--min-effect/--guardrail-margin` 覆盖参数；执行后覆盖只能得到标注了非预声明/策略漂移的探索结果。要用于晋升，须在 experiment YAML 中声明或在执行前加载 baseline policy，再冻结哈希。其余策略参数由 YAML 或基线载入。所有实际值写入 compare.json，不能只写用户显式传入的部分。

退出码：比较完成（无论判定如何）返回 0；输入错误/归档缺失返回非 0。`--fail-on regressed,quality_regression,mixed` 可让指定判定返回 3（为后续 CI 预留，第一阶段仅实现开关本身）。

### 5.5 结构化结论 `findings.json`（`schema: findings/1`）

产出位置：

- `analyze-run` → `runs/<run>/reports/findings.json`：单 run 结论。
- `compare` → `runs/comparisons/<id>/findings.json`：跨 run 结论。

```json
{
  "schema": "findings/1",
  "scope": "run | compare",
  "source": {"run_ids": ["…"], "compare_id": "… | null"},
  "findings": [{
    "id": "sha256(kind|subject)[:16]",
    "kind": "bottleneck_candidate | regression | improvement | quality_regression | data_gap",
    "subject": {"combination": "…", "target": "memory", "phase": "recall", "stage": "vector_search", "metric": "p95_ms"},
    "observation": {"baseline": 820, "candidate": 1150, "delta_rel": 0.40, "ci95": [0.28, 0.53], "unit": "ms"},
    "evidence": [{"path": "reports/profiling_analysis.json", "pointer": "/bottleneck_candidates/0"}],
    "confidence": "supported | hypothesis | inconclusive",
    "next_experiment": "复跑 3 次确认；若成立，比较 recall top_k 与索引参数",
    "suggested_change": null
  }]
}
```

生成规则：

- 单 run：`profiling_analysis.bottleneck_candidates` 每项 → `bottleneck_candidate`（置信度原样继承）；提取器 `unavailable/failed`、`trace.validity != valid`、`evaluation_coverage < min_coverage` → `data_gap`（说明缺什么、导致哪些结论无法给出）。
- 跨 run：明确回退指标生成 regression；仅在组合 improved 且 quality/reliability/required guardrail 都通过时生成 improvement。replicated 且对应 CI/gates 充分时为 supported，其余描述性观察为 hypothesis；不得仅按运行次数提升置信度。质量 gate regressed 生成 quality_regression，inconclusive 或缺必需指标生成 data_gap；附 discovery/confirmation 角色。若有候选 bottleneck，证据中可同时引用，但不将相关性写成因果归因。
- `id` 由 `kind` 与 `subject` 计算，跨 run 稳定，以便追踪同一问题。
- `next_experiment` 为模板化文字（按 kind 和强度选择）；`suggested_change` 第一阶段恒为 `null`，第二阶段接 Skill `tunables`。
- 只含数值、指标名、阶段名和归档内相对路径。

`run_report.html` 增加"结论"区，列出单 run findings；`analysis.md` 同步追加。

### 5.6 团队基线注册表

位置：`--baseline-dir`，否则环境变量 `MEMORY_BENCH_BASELINE_DIR`，否则 `<cwd>/baselines/`（与 `experiment` 的 `<cwd>/runs/` 同根）。该目录**不**加入 `.gitignore`，供团队提交共享。

文件：`baselines/<key>.json`，`key = <benchmark_id>-<sha256(规范化 workload 指纹)[:16]>`。组合分别查找 key；若两个组合 workload 完全相同，它们会命中同一 key，不声称组合 ID 必然产生不同 key。一次晋升遇到同 key 不同 variant/policy 时拒绝歧义，不按输入顺序覆盖。

```json
{
  "schema": "baseline/1",
  "key": "locomo-3fa1…",
  "workload": { … },
  "comparison_policy": { … },
  "policy_sha256": "…",
  "current": {
    "snapshots": [ { …metric-snapshot… } ],
    "attempts": [ { …候选侧完整计划/终态/故障清单… } ],
    "variant": { … },
    "promoted_by": "<git user.name>",
    "promoted_at": "2026-12-01T08:00:00Z",
    "reason": "ogmemory recall 索引参数调整",
    "promotion_kind": "confirmed_improvement",
    "compare": {"compare_id": "…", "discovery_compare_id": "…", "verdict": "improved", "strength": "replicated"},
    "source_run_ids": ["…"]
  },
  "history": [ {…以前的 current，去掉 samples_ms，附当时 comparison_policy 和 policy_sha256…} ]
}
```

命令：

```bash
memory-bench baseline promote --compare runs/comparisons/<id> [--combination ID] --reason TEXT
memory-bench baseline promote --run PATH [--run PATH ...] --force --reason TEXT
memory-bench baseline promote --experiment PATH --force --reason TEXT   # 初始化/重置，仍需完整受控重复
memory-bench baseline show --key KEY | --run PATH
memory-bench baseline list
```

晋升规则：

- 常规晋升只接受 `role=confirmation` 的比较。所选组合在 discovery 和 confirmation 中都必须 improved；两次都满足全部 quality/reliability/required guardrail、策略预声明、每侧至少 min_runs、上下文/硬件/状态完整。不能以 total_verdict 代替该组合条件。
- 两次比较的 baseline 内容哈希、policy、workload/protocol 和候选 variant 相同；确认候选为 discovery 结束后新启动的至少 min_runs 个 run。复用 discovery run、事后调阈值、混合候选版本或未完整执行计划轮次均拒绝。
- key 已存在时，discovery 必须由 against-baseline 生成，confirmation 绑定同一 registry SHA；晋升在每 key 文件锁内重新核对当前文件 SHA、所有归档输入哈希及 gates，再以唯一临时文件 + os.replace 替换。跨 clone 的 git 冲突必须重新核对，不能把本地锁描述为跨机器事务。
- key 不存在时，直接两组 run 的 discovery 加对应 confirmation 也可建立首个基线；两次 registry SHA 均为 null。锁内发现 key 已出现则拒绝，不能覆盖他人初建。
- `current.snapshots` 只保存 confirmation 候选快照，不混入 discovery 候选；current.attempts 保存对应完整清单，包括被排除的测量故障，后续对比不得从成功快照数量推断原始分母。记录 discovery/confirmation IDs、判定策略、来源 run IDs 和晋升原因。
- 所有晋升（包括 force）都要求冻结部署上下文、硬件标签及必要 facts、可验证固定条件、受控 state_policy、同一 variant、完整题集评分（或声明的 performance_only 正确性检查）、至少 min_runs 个完整 run 和零 system/unknown failure。无法分类的失败和缺失条件不能由 force 静默绕过；mock 不能晋升。这些晋升硬条件不随探索性策略的放宽而取消。
- `--force` 仅跳过“已证明提升及新候选确认”，用于首次初始化或显式重置；必须 reason，记录 forced=true 与 `promotion_kind: initialization|reset`，不写成优化成功。初始化也须声明策略、每个 required 指标有完整样本与成功率且满足绝对成功率下限，不能用缺指标的基线缩小后续保护范围。策略变化亦属于 reset，保留旧策略摘要。
- 晋升把旧 current 移入 history，去掉 samples_ms 控制体积，并把替换前的顶层 comparison_policy/policy_sha256 一并固化到该历史条目（两字段必填），不得用重置后的当前策略替代。current 和 history 的 confirmed_improvement 记录均要求 compare.verdict=improved 且 compare.strength=replicated；旧 compare 的不可变 inputs 不变，仍可离线重算。原子替换负责防半写，文件锁和锁内哈希复核负责防丢失更新。
- 平台从不自动晋升；`experiment` 只做对比。
- `promoted_by` 取 `git config user.name`，取不到时用 `unknown`；不写邮箱。

### 5.7 experiment 集成

- YAML experiment 新增 `repeat: int = 1`（≥1）、`compare_baseline: bool = false`、`state_policy: carry_over`、`optimization_target`（默认 memory）、`required_metrics/primary_metrics` 和 `comparison_policy`。新增 Preparation.reset_before_run/state_probe；固定模型控制声明附在实验协议中。CLI `experiment` 支持 `--repeat N`、`--compare-baseline`、`--confirm-of DIR`，后者必须与自动基线对比一起使用。run_experiment 增加对应可空覆盖参数，未给 CLI 参数时使用 YAML。
- repeat 在同一已验证部署上顺序运行全部组合 N 轮，每轮独立 suite；schema 为 profiling-experiment/2，保存 suite_dirs 列表并保留 suite_dir 指向第一轮。按 state_policy 为每个组合每轮执行 reset/probe 与 warmup；不为 carry_over 自动清理，也不把它升级为受控重复证据。
- 执行前冻结 policy 及预期组合×轮次清单；与已有 baseline 对比时先加载其策略，防止执行后选指标。experiment.json 新增 attempts，每项记录 round、combination、planned run ID、status、failure_kind、稳定 reason code、准备状态与开始/结束时间，即使子进程没生成 run 也保留。普通单 suite 比较由 suite_summary 提供同样清单；旧 /1 归档缺少的信息标 unknown。
- 每个 run 照常 `analyze_run()`（随之生成快照与 findings）。
- compare_baseline 在所有预定轮次结束后比较整个 experiment，不能只选成功轮次；confirm_of 透传以形成确认比较。无基线组合 lookup_status=no_baseline、verdict=inconclusive，不视为运行失败。比较结论或比较计算错误独立记录，不覆盖 workload 本身的 status；系统运行失败仍使 experiment failed。
- 普通一轮非零返回记录故障并继续后续预定轮次；中断/归档无法识别等结构性异常保留未完成计划并执行既有 owned cleanup。确认实验与 discovery 分开启动，平台从不自动发起确认或晋升。

### 5.8 CLI 汇总

| 命令 | 作用 |
|---|---|
| `analyze-run`（既有） | 额外写 `metric_snapshot.json`、`findings.json`，报告增加结论区 |
| `compare` | 两组 run/experiment 或注册表基线比较；固定必需/主指标，`--confirm-of` 创建新候选确认 |
| `baseline promote/show/list` | 基线注册表管理 |
| `experiment --repeat N --compare-baseline [--confirm-of DIR]` | 按声明状态协议重复运行，再作 discovery 或 confirmation |

## 6. 隐私与安全

- 快照、compare 结果、findings、基线只含：指标数值、计数、分布样本（无请求 ID）、匿名配对/分组键、版本与配置哈希、受限协议枚举、UTC 运行时间、门槛/故障状态及归档内相对路径。
- 不复制任何 external_artifacts、日志、trace 原文、模型输入输出、凭据、endpoint 或主机身份。基线仅按明确契约保留 git user.name（不含邮箱）；这是身份字段的唯一例外，不从日志或环境复制其他身份信息。
- schema 用 `additionalProperties: false` 约束上述文件，写入前校验，防止后续改动意外带入业务字段。

## 7. 测试与验收

- 单元：run 级质量 bootstrap 与性能两级 bootstrap 固定种子确定；McNemar 仅辅助诊断；质量下界/上界与 margin 边界、必需 guardrail、零分母、截断计数和所有 verdict/strength 均有用例。
- 快照：用现有 fixture 构造带 profiling 与仅 step_timing 的两类归档；提取器失败时 `analyze-run` 仍成功且记 `data_gap`。
- 基线：force 初始化仍拒绝缺上下文/标签、单 run、carry_over 或系统失败；普通 discovery 不能晋升；固定策略的新候选 confirmation 才可晋升；重用候选、配置漂移、事后策略、陈旧 SHA、并发初建/更新及同 key 歧义均拒绝。晋升后删去原 run/当前 registry 再从旧 comparison.inputs 重算仍一致。
- 部署上下文：stub docker 下 `run_deployment` 为每个组合写入 `deployment_context.json` 且早于子进程首次分析；`--memory-config` 覆盖改变 `config_hashes`；`undeploy` 后重算快照指纹不变；硬件标签相同但主机事实不同 → `incomparable`。
- 质量反例：100 题新增 4 错、McNemar p=0.0625 不能因此通过 gate；连续九题升 .01、一题降 .5，平均质量降 .041 不能被符号方向掩盖；BEAM 复核实际层级聚合。缺评分、空 cases、unknown capability 均不冒充 not_applicable；run 多数票不能替代主指标。
- 协议/缺失：judge/模型、题集、资源预算、profiling 配置、状态策略变化影响可比性；候选缺 recall 而 ingest 更快只能 inconclusive。混合 variant、重复 run ID、零有效 run、十轮九次系统失败均不能晋升。
- experiment：stub 下 repeat=2 每组合每轮执行 reset/probe，attempts 保留失败与未完成；只读状态变化失效，carry_over 无法晋升；/1 可读但信息不足只探索，/2 保留 suite_dir 兼容。no_baseline 不影响运行 status，系统失败影响；compare 错误独立记录。
- 隐私：对生成的四类文件做 schema 校验，并断言 fixture 中的原始问题/回答文本不出现在输出中。
- 验收：受控原始配置 E0 至少三轮，force 初始化为参考基线；只改允许的记忆配置运行 E1 discovery，若 improved 则保持配置与策略运行全新 E2 confirmation 至少三轮，再尝试普通 promote。真实数据无改进或质量未决时必须拒绝；功能成功路径用确定性 fixture 保证，不能把实测未通过改写成成功。同规格机器使用共享基线；facts 不符得到 incomparable。更新基线后旧 compare 仍可只靠 inputs 重算。

## 8. 后续阶段接口

- 第二阶段：Skill manifest `tunables`（名称、范围、是否需重启/重新 ingest、影响阶段）→ 填充 findings 的 `suggested_change`；experiment 矩阵生成配置覆盖；locomo_test timing 与多用户报告提取器；production replay 用 payload hash 配对。
- 第三阶段：自动搜索、代码级优化 meta-agent Skill、发版回归与 CI（使用 `--fail-on`）。

## 9. 设计者决定汇总（审阅时请重点核对）

1. 部署上下文由 `run_deployment` 写入每个 run 的 `records/deployment_context.json`；配置哈希取渲染后文件（含覆盖），版本以镜像 digest 为准（§5.2）。
2. 硬件身份采用声明标签 + 自动采集核对（用户确认，§5.2.1）。
3. 质量使用固定题集、完整 run 的实际主指标差与单侧非劣效界；默认 quality_margin=.01，缺证据为 inconclusive，McNemar/符号方向不决定通过（§5.4）。
4. 必需与主指标在候选执行前固定；不以共有指标交集缩减保护范围，所有必需 guardrail 通过才可 improved。
5. reset/probe 属新增逐轮能力，carry_over 不能晋升；失败按工具/系统/未知分类，系统失败保留为可靠性回退。
6. 常规晋升要求 discovery + 全新候选 confirmation、完整受控重复与固定策略；force 只初始化/重置，不绕过数据/协议/可靠性要求。
7. 归档保存不可变完整输入；registry 更新锁内核对 SHA，旧比较不依赖 baseline history 的样本。

## 10. 留给实现者

- 统计遵循 §5.4 的 run 重抽层级与线性插值，保持纯 Python、无新依赖；实现性能可优化，但不得改变估计对象或 静默回退成逐题符号检验。
- `step_timing` 中 operator/action 的具体取值映射（以 `records/steps.json` 现有字段为准）。
- `resources` 摘要字段的具体选取（来自 `analysis.json` 的 `resource_summary`），第一阶段只报告不参与判定。
- `compare_report.html` 版式，沿用现有报告风格。
- §5.4.1 默认阈值是本次修订选定的初始策略，不是实测校准结论。可在候选执行前调整并形成新 policy；不能看过结果后放宽、仍晋升到旧策略基线。

## 11. 方法依据与适用范围

- [Lakens：Equivalence Tests（2017）](https://pmc.ncbi.nlm.nih.gov/articles/PMC5502906/) 说明不显著不能证明没有有意义的损失；本设计采用预先声明容忍度的单侧非劣效门槛，不直接套用文中的 t 检验实现。
- [Saravanan 等：Hierarchical bootstrap（2020）](https://arxiv.org/abs/2007.07797) 说明重抽层级应尊重数据依赖。本阶段质量以完整 run 为单位、固定题集为目标，性能按 run/请求两级，相关性和小重复数的限制必须展示，不声称普遍业务效果。
