# 性能优化飞轮第一阶段开发计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task; if the user chooses delegation, use superpowers:subagent-driven-development. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 打通“原生部署运行 → 指标快照 → 受控对比 → 人工晋升团队基线”的闭环，生成可离线复核的结构化结论。

**Architecture:** 新增独立 `memory_bench_platform.flywheel` 子包，只读归档，负责快照、统计、对比、基线与 findings。部署层在子进程启动前归档上下文；既有分析、CLI 和 experiment 只做薄集成。先交付单 run 快照，再交付显式 run 对比，最后接入基线和重复实验。

**Tech Stack:** Python 3.11+、标准库、现有 Pydantic / jsonschema / pytest；不新增运行时依赖。

**Spec:** [2026-12-01-optimization-flywheel-phase1-design.md](../specs/2026-12-01-optimization-flywheel-phase1-design.md)，以 2026-12-02 修订后的 §5–7 为准。

**Revision:** 2026-12-02。保留独立 flywheel 架构；更新非劣效门槛、固定实验协议、必需指标、可靠性与确认晋升，并固化离线输入。Task 1–10 的工程实现与自动化验证记录见 §6；真实模型优化收益、真实晋升与跨机实测仍待验收。

## Global Constraints

- 主路径为 experiment / run --deployment；flywheel 只读归档，不读取 live deployment state，不导入 result_analysis 私有函数。
- 质量按固定 benchmark 题集的完整 run 实际主指标做非劣效检验，不以多数票或符号检验替代；缺证据为 inconclusive。
- 策略默认值（min_runs不得小于3；晋升零系统/未知失败不可放宽）：`quality_margin=0.01`（绝对 1pp）、`alpha=0.05`、`min_coverage=0.95`、`min_effect=0.05`、`guardrail_margin=0.05`、`min_request_success=0.99`、`max_success_drop=0.01`、`max_system_failure_rate=0.0`、`min_runs=3`、`bootstrap_iterations=2000`。
- 质量通过须评分完整 coverage=1.0、相同预期题集、每侧至少 min_runs 个完整受控 run；min_coverage 只是数据缺口告知阈值，不能将 95% 评分自动当通过。
- 质量使用单侧下界/上界，性能使用双侧 95% CI；线性插值。方法版本、种子、策略与输入归档。不得宣称三次即 statistically significant。
- required_metrics / primary_metrics 与阈值在候选测量前固定；primary 为 required 非空子集。任一必需指标缺失不能靠取交集消除。所有 required guardrail 通过且至少一个 primary 提升才可 improved。
- workload 含固定 protocol 哈希；允许变化的 variant 仅限声明 optimization_target，模型/judge/资源预算等固定条件不能随配置哈希变化。每侧不能混 variant。
- carry_over 为旧 YAML 默认，允许探索但不可晋升；新增 reset_each_run / read_only_seeded 必须归档实际 reset/probe 证据。
- 系统失败不从可靠性分母中删除；failure_kind 使用 harness_failure / system_failure / unknown_failure（正常完成为 null），分别记账。失败 run 可以不参与耗时统计，但不能因此隐藏系统失败。
- strength 为 `indicative / moderate / replicated`；常规晋升要求 discovery 与新候选 confirmation 均通过。force 只初始化/重置，不绕过完整性、状态、硬件、重复数和可靠性要求。
- 缺失值为 null，不填 0，不跨 profiling / step_timing 混比；最多保留 10 000 个延迟样本，完整 count/success_rate 不用截断样本计算。
- 五份 schema 对嵌套对象及动态映射值做明确约束，写前校验；不复制业务内容、日志、凭据、endpoint、主机身份或绝对路径，baseline 的 git user.name 为明确例外，不含邮箱。
- compare.inputs 包含完整不可变快照及原注册表文件；基线更新/原 run 删除后仍可重算。注册表锁内复核 SHA，以唯一临时文件 + os.replace 写入。
- 保留原模块布局、两份 package 注册和旧 experiment/1 读取兼容；不新增调参、tunables、外部 timing 提取器、多用户提取器、自动确认、自动晋升、CI 或告警。
- 当前实现范围为 Task 1–10（Task 10 仅测试与文档）；不包含已有的 .gitignore、CLAUDE.md、outputs/ 等无关改动。

## Review Focus

1. 四题新增错误但 McNemar p=.0625，或九题微升一题大降：不得由诊断检验推出质量通过；覆盖实际 BEAM 分层聚合。任务 3、4、6。
2. recall 缺失、评分不完整、事后删指标或改阈值：只有描述性点值，不能 improved/晋升。任务 4、6、7、8。
3. 三轮缓存/数据延续、十轮九次系统失败：不能当受控重复或只晋升剩下的一次成功。任务 2、6、9。
4. judge/模型、资源、采集方式、题集或单侧 variant 漂移，以及复用 discovery 候选作确认：拒绝可比性/确认链。任务 2、4、6、8。
5. registry 被并发更新、原 run 被删、旧 history 删样本、文本型 case ID：旧比较仍能重算，陈旧晋升被拒绝，产物不泄露内容。任务 1、7、8、10。

---

## 1. 当前代码核对与实施口径

- `RunStorage.init_run()` 使用 exist_ok=True，可由父进程预建 records。context 先由部署父进程写 planned，原生 CLI 在 Cases/Steps/judge 解析完成、workflow 执行之前补齐实际题集与协议并冻结；两步都早于首次 analyze_run。后续重复分析不再改 context。
- 当前 run_deployment 只做 warmup；seed/readiness 在 deployment_lifecycle.deploy 执行。reset_before_run / state_probe 是任务 2 新增能力，不能假定现有 preparation 已支持轮间重置。
- `DeploymentState.config_hashes` 以渲染文件绝对路径为键，image_ids 以容器 ID 为键。归档只保存组合相关逻辑服务/配置键与哈希，不重新渲染配置、不复制容器 ID。
- 原生 case_results 已有 score；BEAM 的实际聚合是 sample → category → overall。质量适配器保存匿名分组与聚合版本，用受信任内建实现复核 primary_score，不加载归档任意代码。固定题集质量以完整 run 为重抽单位，不再多数票合并。
- StepRecord 用 operator_kind 和 inputs.action，StepResultRecord 用 step_id 关联。step timing 保留所有终结 attempt（含失败/重试），不冒充逻辑请求总延迟；judge 不是 step operator，不能虚构 step:judge:*。
- `analyze_run()` 已在写 analysis.json 前生成 profiling；新增快照/findings 在 analysis.json 后、MD/HTML 前调用，不重构其他分析逻辑。
- 硬件快照必须保留 facts；资源摘要只报告实际可得 cpu_mean_pct / mem_used_peak_mb，不把宿主 used memory 改称进程 RSS。
- 比较策略单独计算 policy_sha256，context 记录测量前 declared_policy_sha256。缺声明的历史输入仍可描述性比较，但不会反向补成预声明。参数变化不改变旧 baseline 策略。
- compare 可复用不可变 baseline 输入做全新候选确认，不能称为两侧均独立重测；报告明确共享基线噪声限制。正常晋升仅取 confirmation 候选快照。
- 旧 experiment/1 缺的 attempt/protocol 证据标 unknown，不能从目录存在或退出码 0 推断完整性。相同 workload 的不同组合可能命中同一 baseline key，冲突时拒绝而非覆盖。

## 2. 里程碑与依赖

| 里程碑 | 任务 | 交付结果 | 预计工作量 |
|---|---|---|---|
| M1 归档与协议底座 | 1–3 | schema、状态准备/协议冻结、非劣效统计 | 4–6 人日 |
| M2 单 run 证据 | 4–5 | 可复核聚合、快照、findings 与结论区 | 3–4 人日 |
| M3 受控比较 | 6–7 | 可靠性/质量/必需指标判定、不可变输入与 CLI | 6–7 人日 |
| M4 确认与团队基线 | 8 | 新候选确认链、受控晋升、并发保护 | 3–4 人日 |
| M5 重复实验与验收 | 9–10 | attempt 清单、按协议循环、离线/跨机验收 | 4–5 人日 |

单名熟悉仓库的开发者约 **20–26 人日**，真实模型运行和第二台机器排期另计。相较初版增加了逐轮状态证据、run 级质量门槛及确认链，不能沿用初版 15–20 人日估算。

依赖：`1 → 2`，`1 → 3`，`1 + 2 + 3 → 4 → 5`，`3 + 4 → 6 → 7 → 8 → 9 → 10`。任务 5 与 6 可独立评审；单人执行按本文顺序。

## 3. 文件与接口边界

以下路径均相对仓库根目录。下文命令也均从仓库根目录执行。

| 文件 | 职责 |
|---|---|
| `memory_bench_platform/memory_bench_platform/deployment_context.py` | context 构建/冻结、数据集与协议哈希、硬件采集、逐轮状态证据 |
| `memory_bench_platform/memory_bench_platform/flywheel/__init__.py` | 子包入口，不持有全局注册状态或进行导入时 I/O |
| `memory_bench_platform/memory_bench_platform/flywheel/schema.py` | 规范化 JSON、哈希、schema 校验和校验后写入的小型公用函数 |
| `memory_bench_platform/memory_bench_platform/flywheel/snapshot.py` | 固定内建提取器注册表、快照、workload/variant 构建 |
| `memory_bench_platform/memory_bench_platform/flywheel/stats.py` | 百分位、确定性抽样、run 级质量 bootstrap、性能两级 bootstrap、McNemar 诊断 |
| `memory_bench_platform/memory_bench_platform/flywheel/compare.py` | attempt 清点、分组、固定条件、质量/可靠性/必需指标与比较公共入口 |
| `memory_bench_platform/memory_bench_platform/flywheel/archive.py` | 完整比较输入归档、哈希验证、离线重算及新候选确认链 |
| `memory_bench_platform/memory_bench_platform/flywheel/findings.py` | 单 run / 跨 run findings 及稳定 ID |
| `memory_bench_platform/memory_bench_platform/flywheel/baseline.py` | 固定策略注册、确认晋升、锁内哈希检查与历史 |
| `memory_bench_platform/memory_bench_platform/flywheel/report.py` | compare HTML 与单 run findings 的 Markdown/HTML 片段 |
| `memory_bench_platform/schemas/{deployment-context,metric-snapshot,compare-result,findings,baseline}.schema.json` | 五份版本化外部数据契约 |

不新增插件发现框架、通用任务编排器或数据库。以 schema 为 JSON 返回值的权威契约，不再维护一套重复 Pydantic 模型。

### Task 1：冻结归档契约、校验与规范化工具

**Files:** 创建上表五份 schema、`flywheel/__init__.py`、`flywheel/schema.py`；修改根 `pyproject.toml` 与 `memory_bench_platform/pyproject.toml`；创建 `memory_bench_platform/tests/test_flywheel_schema.py`。

**Interfaces:** `canonical_json(value: object) -> str`，固定 `sort_keys=True`、紧凑分隔符、UTF-8、禁止 NaN/Infinity；`sha256_json(value: object) -> str`；`validate_document(payload: dict, schema_name: str) -> None`；`write_document(path: Path, payload: dict, schema_name: str) -> None`。schema_name 为上表文件名，schema 通过现有 `schemas` 安装包寻址。

- [x] **Step 1: 写失败测试。** `test_all_five_minimal_documents_validate`；`test_nested_business_field_rejected`；`test_nan_and_inf_rejected`；`test_field_order_does_not_change_hash`，断言 `sha256_json({"a":1,"b":2}) == sha256_json({"b":2,"a":1})`。fixture 固定 protocol/declared_policy_sha256、匿名质量分组、纯性能正确性检查声明/结果、多key策略与注册表引用、四种质量 gate、故障分类、七种 verdict、三档 strength、确认角色和 inputs 清单；no_baseline 为 lookup_status，verdict=inconclusive。统计计算使用 JSON 数值，禁止字符串形式的 NaN。
- [x] **Step 2: 验证 red。** `PYTHONPATH=memory_bench_platform python3 -m pytest memory_bench_platform/tests/test_flywheel_schema.py -q`；预期缺少新接口而失败。
- [x] **Step 3: 实现契约与工具。** 公用定义用 schema `$defs`；动态映射如 cases、metrics、config_hashes 使用受约束的值类型。findings subject 不接受任意原始字段。输出错误采用稳定原因码，不复制异常原文。两份 package 列表均加入 `memory_bench_platform.flywheel`。
- [x] **Step 4: 验证 green。** 运行同一测试命令；预期全部通过，并使用临时安装目标分别验证两份项目定义能导入 `flywheel`、找到五份 schema，不修改当前环境。
- [x] **Step 5: 提交。** 仅提交本任务文件，建议 `feat: define flywheel archive contracts`。

### Task 2：归档固定协议并实现逐轮状态准备

**Files:** 创建 `memory_bench_platform/memory_bench_platform/deployment_context.py`；修改同目录 `deployment_config.py`、`deployment_run.py`、`cli.py`；扩展 `memory_bench_platform/tests/test_deployment_config.py`、`test_deployment_run.py`，创建 `test_deployment_context.py`。

**Interfaces:** `collect_hardware_facts() -> dict`；`hash_dataset(path: Path) -> str`；`build_deployment_context(state: DeploymentState, config: DeploymentConfig, group: DeploymentGroup, combination: Combination, *, execution: dict[str, int], model_mode: str, declared_policy: dict | None) -> dict`；`prepare_run_state(group: DeploymentGroup, combination: Combination, *, state_policy: str, docker: DockerClient, containers: dict[str, str]) -> dict`；`finalize_deployment_context(run_dir: Path, *, execution_protocol: dict) -> dict`。另提供 `record_execution_evidence(run_dir: Path, *, evidence: dict) -> None`，将完成后的状态摘要写入既有 run.json.environment.experiment_evidence。context 写入复用任务 1 write_document。Preparation 增加 reset_before_run/state_probe（PreparationStep）；ExperimentOptions 增加 state_policy（默认 carry_over）、optimization_target（默认 memory）、required_metrics/primary_metrics/comparison_policy、固定模型控制声明；DeploymentConfig 增加 hardware_profile。

- [x] **Step 1: 写失败测试。** invoke 内 context 已存在且 planned；workflow 前 finalize 为 frozen，题集/评分/模型/资源/采集配置哈希来自实际解析结果，再分析不改写。mock reset/probe 断言 reset → probe → warmup → pre-run probe → run → post-probe 顺序；只读模式必须无写操作且两次 digest 一致，reset 失败记录 system_failure，carry_over 不能 state_verified。固定条件改变影响 protocol，允许的 memory 配置变化只改 variant；未知模型控制项不能伪造 verified。覆盖 override 渲染哈希、稳定服务键、硬件缺值、文件/目录数据集哈希、实际有效并发和 --hardware-profile 传递。
- [x] **Step 2: 验证 red。** `PYTHONPATH=memory_bench_platform python3 -m pytest memory_bench_platform/tests/test_deployment_context.py memory_bench_platform/tests/test_deployment_config.py memory_bench_platform/tests/test_deployment_run.py -q`。
- [x] **Step 3: 实现接口。** 父进程预建 records、执行本轮准备并写 declared policy 和状态结果；原生 CLI 在评分 Cases/Steps 和 run_contract 就绪、执行前补齐实际协议，再原子冻结；新run用含时区UTC起止时间，旧naive时间保持未知，不靠当前时区猜测。协议只含固定条件，round/run_id/执行时间放准备结果。probe/reset 仅保存白名单摘要；实际命令输出不入共享文件。运行后 probe 结果写 run.json.environment.experiment_evidence 与 suite，再刷新分析/快照；不改已冻结context。子进程首次分析的最终状态证据缺失时保持未决，不能将其提前标成可晋升。state digest 表示逻辑seed身份，不把可变索引布局当固定数据。现有 preparation 的 seed/readiness 生命周期保持原样。
- [x] **Step 4: 验证 green。** 运行同一命令；确认旧 YAML 仍能运行，只降为 carry_over 探索；原有路由、并发、gateway/profiling 和存储预建用例仍通过。
- [x] **Step 5: 提交。** 建议 `feat: archive controlled experiment protocols and state preparation`。

### Task 3：实现非劣效与性能统计原语

**Files:** 创建 `memory_bench_platform/memory_bench_platform/flywheel/stats.py`、`memory_bench_platform/tests/test_flywheel_stats.py`。

**Interfaces:** `percentile(values: Sequence[float], q: float) -> float | None`；`sample_durations(values: Sequence[float], *, run_id: str, metric: str, limit: int = 10000) -> tuple[list[float], bool]`；`exact_mcnemar_worse(baseline: Mapping[str, int], candidate: Mapping[str, int]) -> dict`（仅诊断）；`bootstrap_quality(baseline: Sequence[float], candidate: Sequence[float], *, margin: float, alpha: float, min_runs: int, seed: int, iterations: int = 2000) -> dict`；`bootstrap_delta(baseline: Sequence[Sequence[float]], candidate: Sequence[Sequence[float]], *, q: float, seed: int, iterations: int = 2000) -> dict`。quality 返回 delta_quality/lower_bound/upper_bound/method/degenerate/gate，latency 返回 baseline/candidate/delta_rel/ci95。有效性、coverage 与协议由任务 6 检查，不塞进统计函数。

- [x] **Step 1: 写失败测试。** 断言 `percentile([0,10],.95)==9.5`、空值为 None。固定每侧三次 `[.90]*3` 和 `[.86]*3`、margin=.01，quality gate=regressed；同值/容忍度内提升为 passed 并记录退化分布。下界恰好 -margin 为 inconclusive；任侧少于三次为 inconclusive。McNemar 四失零得为 .0625，不能影响 quality gate。九题升 .01、一题降 .5 的主指标 run 值 .5→.459 必须 regressed。使用非退化 run 分数验证 seed、run 排序不影响结果；质量只重抽完整 run，性能保留两级重抽。10001 样本截断为10000、零分母不产生 NaN。
- [x] **Step 2: 验证 red。** `PYTHONPATH=memory_bench_platform python3 -m pytest memory_bench_platform/tests/test_flywheel_stats.py -q`。
- [x] **Step 3: 实现接口。** quality 以 run primary_score 为单位，差值分布 alpha/(1-alpha) 分位数是两个单侧界，不标双侧95%。lower > -margin 才 passed，upper < -margin 为 regressed，其余 inconclusive；没有多数票或符号检验通过路径。性能按设计 run→请求重抽。使用局部 RNG，种子 SHA-256 派生，禁止 hash()；方法版本、退化标志交由 compare 归档。有限性与取值范围按契约校验。
- [x] **Step 4: 验证 green。** 运行同一命令；核对手算诊断值、四种质量边界、run 层级与样本计数，确认统计结果不等于普遍业务质量保证。
- [x] **Step 5: 提交。** 建议 `feat: add run-level quality noninferiority and deterministic latency statistics`。

### Task 4：实现可复核质量快照与性能来源

**Files:** 创建 `memory_bench_platform/memory_bench_platform/flywheel/snapshot.py`、`memory_bench_platform/tests/test_flywheel_snapshot.py`、`memory_bench_platform/tests/flywheel_fixtures.py`；扩展 `test_beam_benchmark.py` 的归档聚合 fixture；修改 `memory_bench_platform/skills/benchmarks/locomo/manifest.yaml`、`memory_bench_platform/skills/benchmarks/beam/manifest.yaml` 的受限聚合声明，以及`memory_bench_platform/memory_bench_platform/manifests.py` 与 `memory_bench_platform/schemas/benchmark-manifest.schema.json` 的 evaluation 契约验证。

实现时补充的必要元数据接线：`integration.py` 归档实际 evaluation，`deployment_context.py` 在执行前冻结受信任聚合声明，`cli.py` 归档配置的 profiling phases 与完整 step attempts，`workflow.py` 留存独立的终结 attempt 元数据；`test_workflow_executor.py` 验证重试证据与既有最终评分同时保留。均不替换既有评分器、改变重试决策或接入 Task 5 报告逻辑。

**Interfaces:** `build_snapshot(run_dir: Path) -> dict`；`write_snapshot(run_dir: Path) -> dict`；`workload_key(workload: dict) -> str`。来源提取器内部使用 `extract(run_dir: Path) -> dict`（state/reason/payload）；质量适配器增加内部 `recompute_primary(quality: dict) -> float | None`，按受信任且版本匹配的聚合规则工作，不开放动态加载归档代码。

- [x] **Step 1: 写失败测试。** BEAM sample/category 不均衡 fixture，断言重算等于官方层级值且不等于全题均值；continuous 保存 score=.5 而非 passed=False。保存匿名 groups、预期评分题集哈希、capability 与完整 coverage；空 cases/评分失败保持 unknown，不自动 performance_only。context 未冻结或模型 unverified 保留缺口。profiling 有事件时优先，即使 trace 无效；阶段采集缺失回退 step，失败/重试都计入 attempt 数。移动归档、删除 live state 后 fingerprint 稳定；改变任一实际使用输入文件哈希会改变 created_from。
- [x] **Step 2: 验证 red。** `PYTHONPATH=memory_bench_platform python3 -m pytest memory_bench_platform/tests/test_flywheel_snapshot.py memory_bench_platform/tests/test_beam_benchmark.py -q`。
- [x] **Step 3: 实现提取器。** quality 读取 run/context、analysis/summary/case_results 和必要的归档 Cases，提取performance_only检查的id/state/observed/reason（未执行为unavailable），保留匿名分组与聚合定义；由受信任benchmark manifest声明分组mean顺序，通用代码不能按benchmark_id特判；聚合声明只允许有序mean reductions，LoCoMo为全题mean，BEAM依次按(sample,category)、category、全局mean。只用白名单字段复核，原生合成 case ID 可保留，文本型 ID 哈希。profiling 使用 load_client_events 与归档半开阶段窗口匹配、去重；无证据才回退，缺少某个 required metric 由 compare 保留缺口。step 关联 step_id、operator_kind、action；终结 attempt 含失败重试，skipped 不计；无时间窗则 QPS=null。完整计数与截断 samples 分离。created_from 记录全部实际输入 SHA 和 extractor_version；hardware facts 与 protocol 放入快照，execution 保存run起止时间/最终状态证据/策略预声明哈希，key 仅用workload。
- [x] **Step 4: 验证 green。** 运行同一命令；write_snapshot 重复结果一致，variant 变化不改 key，固定协议/题集/资源变化改 key；提取失败只返回稳定原因码，不复制异常内容。
- [x] **Step 5: 提交。** 建议 `feat: preserve auditable quality aggregation and controlled metric snapshots`。

### Task 5：接入单 run findings 和结论区

**Files:** 创建 `flywheel/findings.py`、`flywheel/report.py`、`memory_bench_platform/tests/test_flywheel_findings.py`；修改 `result_analysis.py`，扩展 `memory_bench_platform/tests/test_result_analysis.py`。完整路径以前述文件表为准。

**Interfaces:** `build_run_findings(run_dir: Path, snapshot: dict, *, min_coverage: float = 0.95) -> dict`；`render_run_findings_markdown(findings: dict) -> str`；`render_run_findings_html(findings: dict) -> str`。findings 的 ID 为 `sha256(kind + '|' + canonical_json(subject))[:16]`。

- [x] **Step 1: 写失败测试。** bottleneck 的 supported/hypothesis 原样继承；缺 extractor、未冻结协议、无效 trace、低覆盖率或缺评分产生 data_gap；每项 evidence 指向真实归档文件与 JSON Pointer。提取器抛异常后 `analyze_run()` 仍产出既有报告与 data_gap。连续分析两次，findings ID 不变，Markdown/HTML 只有一个结论区，analysis 返回字段不变。
- [x] **Step 2: 验证 red。** `PYTHONPATH=memory_bench_platform python3 -m pytest memory_bench_platform/tests/test_flywheel_findings.py memory_bench_platform/tests/test_result_analysis.py -q`。
- [x] **Step 3: 实现薄集成。** 在 `write_analysis_json()` 后生成 snapshot/findings，随后把片段加入既有 Markdown/HTML。只映射 bottleneck 的受控字段和数值，不复制自由文本详情；`next_experiment` 使用模板，`suggested_change` 恒 null。旧外部归档不接 timing_report 提取器，只产出已支持字段和数据缺口。不要重构现有分析代码。
- [x] **Step 4: 验证 green。** 运行同一测试命令；保留故障 run 的既有 observed score 展示，同时快照 validity 仍阻止其用于正常性能判定。
- [x] **Step 5: 提交。** 建议 `feat: add structured run findings and report conclusions`。

### Task 6：实现完整 attempt 记账与受控比较 gates

**Files:** 创建 `memory_bench_platform/memory_bench_platform/flywheel/compare.py`、`memory_bench_platform/tests/test_flywheel_compare.py`；复用 flywheel_fixtures.py。

**Interfaces:** `CompareOptions` 为不可变策略对象，字段/default 与 Global Constraints 一致，另含 `required_metrics: tuple[str,...]`、`primary_metrics: tuple[str,...]`、`method_version: str`。`SnapshotInput(snapshot: dict, source_ref: str, snapshot_sha256: str)`；`ResolvedGroup(inputs: tuple[SnapshotInput,...], attempts: tuple[dict,...], planned_count: int | None, comparison_policy: dict | None)`。导出 `resolve_inputs(paths: Sequence[Path], *, cwd: Path) -> dict[str, ResolvedGroup]`、`compare_groups(baseline: dict[str, ResolvedGroup], candidate: dict[str, ResolvedGroup], *, options: CompareOptions, options_by_group: Mapping[str, CompareOptions] | None = None) -> dict`。纯计算不写文件、不调用部署服务。

- [x] **Step 1: 写失败测试。** 参数化七种 verdict、indicative/moderate/replicated、四种 quality gate、所有 required guardrail 和总览优先级。核心反例：baseline 有 ingest/recall，candidate 缺 recall 且 ingest 更快，只能 inconclusive；十轮九次 system_failure 不得隐藏为一轮 improved；harness failure 保留分母但不误记性能回退，unknown failure 不能晋升。覆盖覆盖率 .949/.99、相同题集但漏评、空 cases/unknown capability、每侧单 variant、judge/模型/资源/采集变化、同ID重复/冲突、仅一侧组合。三个完整 run 的 .90→.86 应 quality_regression，连续 .5→.459 同样阻断。默认不给策略时 missing_metric_policy；事后 CLI 策略标非预声明。
- [x] **Step 2: 验证 red。** `PYTHONPATH=memory_bench_platform python3 -m pytest memory_bench_platform/tests/test_flywheel_compare.py -q`。
- [x] **Step 3: 实现流程。** 按设计 §5.4.2 顺序：完整 attempts→故障分类→固定条件/单侧variant→可靠性→质量→必需指标/性能。/1 缺证据标 unknown，/2 清点计划轮次；同 run 不增加次数。仅已有明确类型映射可定 harness/system，其他 unknown；run_validity=false 不是删除系统失败的理由。quality 先核对评分完整与受信任聚合，再调用任务3。所有 required guardrail passed 且至少一个 primary improved 才组合 improved；其余保留未决原因。不因选择展示指标缩减 policy。无效/不可比可报告已有观察，但不发布 improvement finding。
- [x] **Step 4: 验证 green。** 运行同一命令；断言 .01 成功率下降边界不触发“超过”规则，绝对成功率仍须≥.99；guardrail 上界等于 .05 为未决、低于才通过。质量边界按任务3。对照设计固定 total_verdict 优先级，不丢 gate 详情。
- [x] **Step 5: 提交。** 建议 `feat: gate comparisons on protocol quality reliability and required metrics`。

### Task 7：交付不可变比较归档、确认入口及报告

**Files:** 创建 `flywheel/archive.py`，扩展 `flywheel/compare.py`、`findings.py`、`report.py`，修改 `cli.py`；创建 `memory_bench_platform/tests/test_flywheel_cli.py`、`test_flywheel_report.py`，扩展 test_flywheel_findings.py。

**Interfaces:** `run_compare(baseline_paths: Sequence[Path], candidate_paths: Sequence[Path], *, cwd: Path, options: CompareOptions, against_baseline: bool = False, baseline_dir: Path | None = None, confirm_of: Path | None = None) -> Path`；`recompute_comparison(compare_dir: Path) -> dict`（内部/测试调用，不新增 CLI）；`validate_confirmation(discovery_dir: Path, candidate_groups: dict[str, ResolvedGroup], *, options: CompareOptions) -> dict`；`build_compare_findings(compare_result: dict, *, candidate_findings: Sequence[dict]) -> dict`；`render_compare_html(compare_result: dict, findings: dict) -> str`。

- [x] **Step 1: 写失败测试。** 创建比较后删除原 run、覆盖 registry 并截断 history，recompute 仍得到相同 gates/CI/verdict；修改 inputs 哈希拒绝。确认链测试新候选run、启动时间严格晚于 discovery 完成、run ID 不重叠、baseline/policy/protocol/variant 完全一致；改门槛/候选版本/复用旧run拒绝。HTML 显示 role、one-sided quality bounds、two-sided latency CI、全部 gate、失败分母、退化分布和共享baseline限制；文本转义。quality 或 guardrail 未决不生成 improvement，缺口生成 data_gap。CLI 正常比较返回0，输入错误非0，fail-on 命中3。
- [x] **Step 2: 验证 red。** `PYTHONPATH=memory_bench_platform python3 -m pytest memory_bench_platform/tests/test_flywheel_cli.py memory_bench_platform/tests/test_flywheel_report.py memory_bench_platform/tests/test_flywheel_findings.py -q`。
- [x] **Step 3: 实现归档。** comparison 下 inputs/baseline、inputs/candidate 保存完整快照，inputs/baseline_registry/<key>.json分别保存原文件，inputs.baseline_registry逐key记录path/SHA；compare.json 冻结 attempts、策略与方法版本、来源引用、UTC started_at/completed_at、种子和哈希。每组合保存实际policy及baseline_key；顶层policy只作共同摘要，多个key不能共用一个registry哈希。单run findings 中经重新核验的结构化瓶颈记录复制至inputs/evidence并登记哈希，确认时复制discovery的manifest与inputs至inputs/discovery，引用不越出归档。recompute只读inputs，无原目录依赖。--required-metric/--primary-metric/--quality-margin/--alpha/--min-effect 等参数归一到 policy，非预声明仅探索；--confirm-of 使用 discovery 冻结的策略和baseline，不能事后修改。against-baseline 的注册表加载在任务8接入。confidence 依据 gates/CI 与受控重复，不按次数直接 supported。
- [x] **Step 4: 验证 green。** 运行同一命令；检查所有共享路径受归档根约束、无父目录段，evidence pointer 可解析。生成 improved/mixed/inconclusive 三份 fixture HTML，打开检查可读性；新候选确认明确标注基线快照被复用，不称独立双侧 A/B。
- [x] **Step 5: 提交。** 建议 `feat: archive immutable comparison evidence and candidate confirmations`。

### Task 8：固定策略注册表与确认后晋升

**Files:** 创建 `flywheel/baseline.py`、`memory_bench_platform/tests/test_flywheel_baseline.py`；扩展 archive.py、compare.py、cli.py 与 test_flywheel_cli.py。

**Interfaces:** `resolve_baseline_dir(cwd: Path, explicit: Path | None = None) -> Path`；`load_baseline(directory: Path, key: str) -> dict | None`；`list_baselines(directory: Path) -> list[dict]`；`promote_compare(compare_dir: Path, *, directory: Path, combination: str | None, reason: str) -> Path`；`force_promote(paths: Sequence[Path], *, cwd: Path, directory: Path, reason: str) -> list[Path]`。统一复用 workload_key 和 CompareOptions；current 保存 confirmation 候选，baseline 顶层固定 comparison_policy/policy_sha256，current.attempts保留候选完整清单及排除项。

- [x] **Step 1: 写失败测试。** discovery 即使 improved 仍拒绝晋升；至少三次完整的新候选 confirmation 两次gates均通过才成功。force 初建/重置必须reason，仍拒绝单run、无context/profile/facts、carry_over、mock、质量不完整、模型控制unverified、系统/未知失败。已有key要求against-baseline和当前SHA一致；空key直接discovery+confirmation可初建，但锁内出现key则拒绝。候选/输入篡改、同key不同variant/policy、双进程同时更新均拒绝过期写；history删samples并保留替换前comparison_policy/policy_sha256；策略重置后缺任一历史策略字段须拒绝，current/history的confirmed_improvement遇任何非improved verdict或非replicated strength均拒绝。原比较仍可重算。路径优先级、重复--run参数、show/list、用户名unknown且无邮箱保持。
- [x] **Step 2: 验证 red。** `PYTHONPATH=memory_bench_platform python3 -m pytest memory_bench_platform/tests/test_flywheel_baseline.py memory_bench_platform/tests/test_flywheel_cli.py -q`。
- [x] **Step 3: 实现注册表。** 初次force写 promotion_kind=initialization，重置为reset，不能伪称proved improvement；两者仍核对完整性/状态/min_runs/可靠性，所有required有样本与成功率且满足绝对成功率下限。常规晋升锁内验证 discovery/confirmation 不可变输入、选中组合全部 gates、候选新鲜度及 policy 预声明，再核对registry SHA，以唯一临时文件+os.replace 写入。已有key的policy变化必须force reset。确认使用同一baseline快照；current仅取确认候选，保留完整attempts，不从成功快照数推断原始分母；记双方compare IDs。缺profile的against-baseline报声明错误，有profile但无key才lookup_status=no_baseline。注册表不加入gitignore，不把本地锁称为跨clone事务。
- [x] **Step 4: 验证 green。** 运行同一命令；完整执行“force参考基线→discovery→fresh confirmation→promote→history”，复制baseline目录后仍可无原run参与比较。检查旧比较inputs不受晋升影响。
- [x] **Step 5: 提交。** 建议 `feat: require controlled fresh-candidate confirmation for baseline promotion`。

### Task 9：接入协议驱动 repeat、attempt 清单与自动比较

**Files:** 修改 `deployment_config.py`、`deployment_run.py`、`profiling_experiment.py`、`cli.py`、`deployment_store.py`、`deployment_lifecycle.py`（轮间及清理的原部署身份保护）；扩展 `memory_bench_platform/tests/test_deployment_config.py`、`test_deployment_run.py`、`test_profiling_experiment.py`、`test_flywheel_compare.py`、`test_flywheel_cli.py`。

**Interfaces:** 任务2定义的配置模型继续使用；`run_experiment(..., repeat: int | None = None, compare_baseline: bool | None = None, confirm_of: Path | None = None)`；ExperimentResult 保留原字段与 suite_dir，增加 `suite_dirs: tuple[Path,...]=()`。/2 文件新增 attempts 与冻结的 comparison_policy/policy_sha256；suite_summary 的每组合记录也增加 failure_kind、准备结果与时间，不能仅记录成功run。

- [x] **Step 1: 写失败测试。** repeat=2只deploy/verify一次，逐组合逐轮调用状态准备，产生两suite与不同run ID；预定attempt清单先写，子进程未启动/无run目录也保留失败记录；attempted从准备开始计，reset失败计入分母。第二轮system failure使experiment failed且比较计入分母；harness/unknown不能自动变completed。YAML/CLI可空覆盖，repeat≤0拒绝；未声明policy的旧YAML可跑但不可晋升。compare_baseline/confirm_of透传且不自动启动下一实验或promote；no_baseline不改变workload status，compare错误独立记录。/1可读但缺证据unknown，suite_dir仍指第一轮。
- [x] **Step 2: 验证 red。** `PYTHONPATH=memory_bench_platform python3 -m pytest memory_bench_platform/tests/test_profiling_experiment.py memory_bench_platform/tests/test_deployment_config.py memory_bench_platform/tests/test_deployment_run.py memory_bench_platform/tests/test_flywheel_compare.py memory_bench_platform/tests/test_flywheel_cli.py -q`。
- [x] **Step 3: 实现循环。** 启动任何candidate前加载registry/discovery冻结policy并校验声明，写组合×轮次计划。每轮由现有suite发现机制定位唯一suite，立即归档路径与attempts；普通非零run记故障并继续预定轮次，中断/结构异常保留未完成项并走原owned cleanup。每run仍analyze。结束对整个experiment比较，比较异常与运行status分开写，避免通用record(failed)污染workload状态。是否reset由任务2协议执行，不再复用“preparation自动清理”的假设。
- [x] **Step 4: 验证 green。** 运行同一命令；已有fresh/existing deployment/owned cleanup/分析次数不回退。确认事件顺序及预声明时间早于每个candidate workload，confirm_of仅在自动基线比较模式有效。
- [x] **Step 5: 提交。** 建议 `feat: preserve complete repeat attempts and predeclared comparison policies`。

### Task 10：闭环反例、隐私与真实验收

**Files:** 创建 `memory_bench_platform/tests/test_flywheel_e2e.py`、`docs/optimization-flywheel-phase1.md`；更新 docs/deployment-yaml.md 与 README.md 的相关使用说明。不提交runs；团队baseline按其共享范围单独提交。

**Interfaces:** 无新公共接口，使用任务2–9 CLI与不可变归档完成验收。

- [x] **Step 1: 写失败集成验收。** 固定三批完整受控run：E0参考、E1发现、E2新候选确认；只有完整链可promote。分别注入四题新增错、连续质量大幅下降、缺recall、九次系统失败、状态digest变化、judge/资源漂移、candidate重用和事后改policy，断言拒绝并有对应gate原因。晋升后删除原run和registry，仅inputs可重算；夹带唯一业务文本/凭据/URL/文本ID，五类JSON及新增HTML中均不出现，git user.name例外受控。
- [x] **Step 2: 验证 red。** `PYTHONPATH=memory_bench_platform python3 -m pytest memory_bench_platform/tests/test_flywheel_e2e.py -q`。
- [x] **Step 3: 补齐衔接与指南。** 文档提供显式state_policy/reset/probe、模型控制、required/primary策略、E0初始化→E1 discovery→E2 confirmation→promote示例，解释单侧质量界、固定题集范围、carry_over/未知控制仅探索、force限制与共享baseline噪声。不添加自动调参/确认/晋升。
- [x] **Step 4: 验证 green。** 先运行下节聚焦与一次平台回归，再做真实验收；缺真实improved/第二台机器时记录待验收，不能把fixture成功等同实测成功。
- [x] **Step 5: 提交。** 建议 `test: validate controlled discovery confirmation and offline reproducibility`。只提交本任务测试与文档。

## 4. 验证命令与放行标准

### 自动化回归

从仓库根目录执行，先做聚焦检查：

```bash
PYTHONPATH=memory_bench_platform python3 -m pytest memory_bench_platform/tests/test_flywheel_*.py memory_bench_platform/tests/test_deployment_context.py memory_bench_platform/tests/test_deployment_config.py memory_bench_platform/tests/test_deployment_run.py memory_bench_platform/tests/test_profiling_experiment.py memory_bench_platform/tests/test_result_analysis.py memory_bench_platform/tests/test_beam_benchmark.py -q
```

聚焦检查通过后，再运行一次平台回归：

```bash
cd memory_bench_platform
PYTHONPATH=. python3 -m pytest tests -q
```

放行标准：所有新契约与新增测试通过；既有分析、部署路由和生命周期测试通过。环境依赖导致的 skip 必须列明，失败必须区分既有基线问题和本次引入的问题；无新改动时不重复跑完整套件。

### 真实单机与跨机验收

1. 机器A声明hardware_profile、模型/评分/资源/测量固定条件、required/primary和阈值；选reset_each_run或有证据的read_only_seeded，准备命令必须有成功结果/state digest。carry_over不能用于晋升验收。
2. 原配置执行E0 `experiment --config <yaml> --repeat 3`。核对每组合三次完整attempt、coverage=1、相同题集与单一variant、零系统/未知故障；`baseline promote --experiment <E0> --force --reason <初始参考>` 初始化参考，不宣称优化成功。
3. 仅改变允许的记忆配置，E1 `experiment --config <yaml> --repeat 3 --compare-baseline`。workload/protocol/key/policy不变，variant按预期改变；检查全部quality/reliability/required guardrail及CI。若非improved，保留真实结论并停止常规晋升路径。
4. E1若improved，保持配置与策略，另行启动E2 `experiment --config <yaml> --repeat 3 --compare-baseline --confirm-of <E1-compare>`；三次candidate均在discovery结束后启动、ID与E1不重叠。基线快照被复用的限制写明。
5. 仅E2也improved且所有契约满足时，`baseline promote --compare <E2-compare> --combination <ID> --reason <说明>`。若质量未决/回退或性能未通过，必须拒绝；真实提升晋升仍标待验收，成功功能路径由确定性fixture覆盖。
6. 更新registry并裁剪history后，复制旧comparison目录到另一根路径、删除原run/部署状态，使用归档inputs重算同一method/policy，核对gates、CI和verdict一致。
7. 机器B获取共享baseline，以同规格/事实/协议执行，检查可比性、适用范围和重复波动；不同facts却复用同标签必须incomparable。真实跨机未执行时明确保留待验收。
8. 检查新run/compare报告完整呈现质量界、可靠性分母、必需指标、状态准备、discovery/confirmation角色及限制，全部共享产物通过schema与敏感内容检查。

## 5. 完成定义与范围边界

- M1：planned→frozen协议、实际reset/probe、固定/可变条件、五份schema和确定性统计均有测试。
- M2：quality主指标可复核，完整来源哈希与facts留存；提取故障不破坏既有analyze-run报告。
- M3：七种verdict、四种quality gate、三档strength、可靠性故障分母、必需指标缺失、策略预声明均有反例；immutable inputs可独立重算。
- M4：常规晋升须新的candidate confirmation，force保留硬门槛；锁内SHA复核及history不破坏旧比较，所有拒绝路径有测试。
- M5：/1兼容但不冒充证据齐全，/2记录全部attempt；no_baseline与compare故障不覆盖workload状态，真实结果按实际通过/未决/待验收记录。
- 首阶段只验证已测固定题集和已声明条件，不证明未测业务的普遍效果；经验bootstrap受重复数和噪声限制，不用significant标签承诺精度。

本计划已对照修订设计 §5.1–5.8、§6、§7：四项核心修订及其依赖的离线输入、并发与隐私都有任务和验收。第二、三阶段功能不纳入本次实现。

## 6. Task 1 实施与验证记录（2026-12-02）

- 起始提交：`5413b65a74c0acfac046c69e177329425192d16d`；分支：`codex/optimization-flywheel-task1`。只实现 Task 1 的归档格式、校验、规范化与包注册，未实现统计/比较/晋升行为。
- 契约单元测试：95 项通过；最初 64 项因新接口缺失而失败，再实现并验证。补充的 UTC 日期回归也经历失败→通过，不依赖 jsonschema 的可选 date-time extra。
- 根项目和平台子项目均成功构建 wheel、分别安装到临时目标；从安装目标导入 flywheel 并验证五类归档，跨文件引用全部离线解析（审查修复后重新构建验证）。
- 全量平台回归（平台子目录运行）：1650 项通过、11 项失败。以下 11 项均在未修改的起始提交单独复现；8 项涉及 macOS 缺少 Linux /proc，3 项为既有 CLI argv 未定义。未为 Task 1 修改无关实现。

```text
tests/test_e2e_stub_run.py::test_stub_run_creates_run_json_and_summary
tests/test_external_entrypoints.py::test_external_runner_missing_output_becomes_failed_summary
tests/test_external_entrypoints.py::test_cli_run_openclaw_import_entrypoint_copy_mode_builds_platform_report
tests/test_external_entrypoints.py::test_external_runner_receives_version_override_env
tests/test_multi_user_replay.py::test_abbreviated_explicit_integration_conflict_is_rejected
tests/test_multi_user_replay.py::test_cli_workload_config_runs_and_analyzes
tests/test_multi_user_replay.py::test_run_cli_accepts_profiling_config_for_multi_user
tests/test_resource_monitor.py::test_resource_monitor_prepares_clusterbench_style_csv_files
tests/test_resource_monitor.py::test_resource_monitor_background_sampling_writes_multiple_rows
tests/test_resource_monitor.py::test_resource_monitor_cpu_sampling_uses_delta_between_snapshots
tests/test_resource_monitor.py::test_resource_monitor_disk_and_network_sampling_use_deltas
```

独立审查后的同一修复批次补齐了父目录引用拒绝、纯性能正确性声明/结果、多组合独立策略与注册表引用、模型绝对路径拒绝，以及成功率范围约束。相关问题先复现再修复；比较与晋升的跨文档语义仍属于后续任务。

### PR #34 检视修复（2026-12-03）

- history 条目新增必填 comparison_policy/policy_sha256，保留策略重置前的门槛；current/history 的 confirmed_improvement 均仅允许 compare.verdict=improved。
- 两项分别测试复现后修复：历史策略路径先出现 5 项失败；确认晋升的两个位置、六种非 improved 判定共 12 项失败。修复后全部 113 项契约测试通过。
- 两种 wheel 分别安装后均通过 113 项测试；全量平台回归为 1668 通过、11 项既有失败，与上列失败集合一致，无新增失败。

追加检视修复（2026-12-03）：current/history 的 confirmed_improvement 记录进一步要求 compare.strength=replicated。两处 indicative/moderate 共 4 个负例先复现失败后修复，replicated 正例保持通过；契约测试和两种 wheel 安装后测试均为 119 项通过。全量回归 1674 通过、11 项既有失败，与前述集合一致。


### Task 2 实现与验证（2026-12-03）

已接入逐轮 reset/probe、planned → frozen 的原生协议归档、父进程最终状态证据及离线分析刷新；使用含时区的 UTC 起止时间。硬件、当前组合的镜像、实际渲染配置、题集、评分模型/模板、有效并发和测量设置均可追溯。使用方法见 [部署配置说明](../../deployment-yaml.md#逐轮状态准备与协议归档)。

- 模型控制声明为渲染配置中的 JSON pointer；私密或未知标识、缺少 revision/settings 时不伪造 verified。未实现的 benchmark 聚合契约保持 unknown/null，总 controls_status 为 unverified；指标快照、统计、对比和晋升继续留在后续任务。
- 旧 YAML 保持 carry_over；Mock 模式从实际拓扑确定，声明不一致时拒绝。只读模式拒绝可能写入的 workflow，并要求前后逻辑 seed digest 相同。准备失败或不完整归档不会中断后续组合；experiment 对 planned-only 子归档记录 analyze unavailable。
- 独立审查的八项回归用例先失败后修复，覆盖模型隐私/缺值、共享 Mock 路由、Mock 模式、插件随机 token 与 memory 渲染配置摘要、评分题集、空归档和 suite 继续执行；另补充存储拓扑与固定 Agent 镜像约束。OpenClaw token 从固定摘要移除，memory 插件配置归入 memory 变体，模型设置仍作为固定控制归档。
- openGauss237 使用 `/home/fangt/flywheel-task2-20261203/` 隔离目录及 venv；未修改版本 b8efda9 的全量基线为 1682 通过、3 项既有 multi-user CLI argv NameError 失败。测试使用临时无网络 ARM64 Docker 容器验证真实 reset/probe，结束后清理，不修改现有部署。

- 最终版本在 openGauss237 的全量回归为 **1721 通过、3 项既有失败**；三项失败与 b8efda9 基线一致，均为 `tests/test_multi_user_replay.py` 中已存在的 CLI `argv` NameError，没有新增失败。日志：`/home/fangt/flywheel-task2-20261203/task2-platform-final.log`。本地与远端 280 个 Python 文件的 SHA-256 一致。
- 最终本地针对性测试 **203 通过、1 项 Docker 环境跳过**；该 Docker 用例已在 openGauss237 的专项及全量回归中实际通过。两种安装入口重建 wheel 后均可导入 deployment_context，并分别通过 **120 项**离线契约测试。


### PR #35 检视修复

针对 aea958a 的三项意见均经复现确认需要处理：补入模型代理的实际服务与镜像，并防止其被 memory 优化目标过滤；预热后启动子运行前再校验逻辑 seed，失败时保持 planned 且不启动 workflow；固定协议摘要加入运行器解析后的 HTTP/CLI 传输方式，包含 trace 注入、样本和 Gateway 覆盖，避免复制端点或凭据。

新增回归用例先复现后修复。最终本地专项测试 325 通过、1 项 Docker 环境跳过；openGauss237 全量回归 1796 通过、3 项既有 CLI argv NameError 失败，失败集合与基线一致，无新增失败。远端 286 个 Python 文件与本地校验一致，包含真实 Docker reset/probe 用例。两种安装入口构建的 wheel 均通过 120 项契约测试，并验证了安装包中的传输解析与 trace 覆盖。


追加检视修复：针对 202730e 的意见 206887406，已复现只变更 LLM/Embedding 上游时固定协议摘要相同的问题。将实际代理服务构造出的 PROXY_CONFIG 解析为规范化 JSON 后仅归档 SHA-256，逻辑键为 memory_token_proxy/upstream.json；该摘要与代理镜像一样不受 memory 优化目标过滤。回归用例分别切换两类上游，核对摘要与部署容器环境中的有效配置一致，并断言归档不含地址原文。

本轮验证：本地相关测试 289 通过、1 项 Docker 环境跳过；openGauss237 全量回归 1798 通过、3 项既有 CLI argv NameError 失败，失败集合与 202730e 一致，无新增失败。两种 wheel 安装后分别通过 120 项契约测试及新增的 2 项上游配置回归；远端 286 个 Python 文件校验与本地一致。

### Task 3 实现口径

- 仅增加 flywheel.stats 及统计测试；质量以完整 run 的主分数为重抽单位，alpha/(1-alpha) 为两个单侧界；性能点值使用合并请求分位数，CI 按 run→请求两级重抽。McNemar 为共同 case ID 上的单侧精确二项诊断，不产生质量通过路径。
- 原语接收匿名 run，按数值内容规范化顺序并保留重复和分组；比较层仍须用两侧 run ID、metric、方法版本与 policy 哈希派生 seed。原语用 SHA-256 分离局部 RNG，确定性保留最多 10000 个耗时，保留选中事件的原始顺序，不能用留存样本数替代完整请求计数。
- 默认 2000 次重抽；原语允许正整数 iterations 供独立小样本复算，生产比较策略仍固定 2000。空或不足 min_runs 的质量输入仅展示 observed delta、无置信界；空性能 run、任一零分母或不可表示的相对差均使 CI 不可用，不丢弃这些重抽结果。
- 对常量分位数直接返回原值，同号端点用差值插值、异号用加权插值，避免倒置区间与溢出。质量方法 v2 按输入浮点数的最短十进制表示（与 JSON 归档一致）计算精确有理数：用共同整数单位重抽、精确计算均值差和分位数，再与十进制 margin 严格比较，仅在输出数值时转为浮点数。阈值相等为 inconclusive，无模糊容差，不吞掉合法极小 margin 或相邻可表示值的差异。方法版本与退化标志显式返回/提供；不宣称小重复数等于普遍业务质量保证。


Task 3 验证：84 项统计测试在本地及 openGauss237 均通过；两种 wheel 安装后各通过 204 项统计/契约测试。Mac Python 3.11 与 ARM Linux Python 3.13 的确定性统计测试向量 SHA-256 相同，远端 288 个 Python 文件与本地一致。另检查 19985 组有限浮点端点的分位数范围；在 openGauss237 以每侧 3 个 run、每 run 10000 个耗时、2000 次重抽计算一次 p95 CI，实际约 28.147 秒（仅为统计计算开销，不是被测系统性能收益）。

全量平台回归在 openGauss237 为 1882 通过、3 项既有失败；失败集合与 2e4af9d 一致，无新增失败：

```text
tests/test_multi_user_replay.py::test_abbreviated_explicit_integration_conflict_is_rejected
tests/test_multi_user_replay.py::test_cli_workload_config_runs_and_analyzes
tests/test_multi_user_replay.py::test_run_cli_accepts_profiling_config_for_multi_user
```

以上均为既有 CLI argv NameError；本轮不扩大范围修改。Task 4–10 仍待实现，完整性/coverage/可比性和晋升门槛不由这些纯统计函数判定。相对差在严格性能阈值附近也会有浮点舍入，任务 6 的 gate 比较须对此单独处理。

PR #36 追加检视修复（207044012、207044150）：两项意见均已复现，原 v1 的相对容差无法覆盖均值相减的舍入误差。默认 margin=0.01 下 0.95→0.94 误判 passed、0.96→0.95 误判 regressed；margin=0.0001 下 0.9→0.8999 也误判 passed。现改用上述十进制精确算术，质量方法标识升级为 run-mean-bootstrap-one-sided/v2，替代 v1 的容差判定；方法版本参与 RNG 派生，因此重算须使用对应版本。

新增 8 项回归用例，覆盖三组等值边界、相邻可表示分数与 margin 的双向判定、非恒定 run 均值差；保留已有极小分数和 margin 用例。本地 92 项统计测试通过，两种 wheel 安装后分别通过 212 项统计/契约测试，并能加载校验全部 5 份 Schema。Mac Python 3.11 与 openGauss237 ARM Python 3.13 的统计验证向量 SHA-256 一致，远端全部 318 个受版本控制的 Python 文件与本地一致。

本次 openGauss237 全量回归 1890 通过、3 项失败，失败集合与修复前 769b077 的 1882 通过、3 项失败完全一致，仍为上述 CLI argv NameError，无新增失败。远端日志：/home/fangt/flywheel-pr36-quality-boundary/platform.log。


### Task 4 实现口径

- `build_snapshot` 只读归档，`write_snapshot` 校验后原子写入自身报告；提取器共享输入读取器，返回 state/reason/payload，并记录所有实际读取文件的 SHA-256、缺失文件的 null 与 extractor_version。不读取部署 live state，不导入 result_analysis 私有函数。
- 身份来自真实 RunRecord 的 source_id（含命名入口时拆出 benchmark），与归档 run_contract.selection 交叉核对。工作负载只含固定条件；镜像、配置及被测版本保存在 variant，缺采集指标不会缩小声明的 profiling phases 或改变 key。
- 只接受受信任 manifest 声明且与运行前冻结协议一致的有序 mean reductions。LoCoMo 取二元 passed，BEAM 保留连续 score，按 (sample,category)→category→全局的 statistics.mean 重现官方权重和逐层舍入；不加载归档 handler。历史声明缺失或实现版本不匹配保持 unknown。全部 case/sample/category 标识哈希匿名化，保留评分覆盖度及预期题集哈希。
- 正确性检查必须由 performance_only 协议预先声明；未执行为 unavailable。重复 ID、类型冲突及矛盾结果不能升级为 passed。核对 summary 身份、主指标、可得题数和覆盖度，核对冻结聚合、准备/初始/post digest 与最终状态；read_only_seeded 要求前后相同，reset_each_run 允许运行后状态变化。证据不足不发布 state_verified=true。
- step_attempts 只新增终结 attempt 的计时元数据，不复制业务输出；既有 step_results、重试和评分语义保留。skipped/pending/running 不计；失败重试进入完整 count/success_rate，最多留存 10000 个确定性延迟样本，无可靠时间窗则 QPS=null。旧归档缺失早期 attempt 时明确不可用。
- profiling 使用 load_client_events、归档半开阶段窗口及去重，忽略 trace.validity 对性能来源的干扰。通用 production-replay 分支记录实际读取路径；混合 native/replay 或专用多用户来源明确保留缺口。现有 native profiling events 只反映最终重试，有重试时标 incomplete_retry_events 并回退完整 step attempts，避免改变旧 profiling 报告或将幸存样本冒充全部请求；不混合两种来源补指标。
- 资源只取已有归档字段：有效 host cpu_idle_avg 可推导 cpu_mean_pct=100-idle，mem_used_peak_mb 保留宿主 used memory 的原语义；不冒充进程 RSS。无时区或无法转 UTC 的时间为 null，损坏/缺失文件产生稳定原因码，不复制异常内容。拒绝报告目录符号链接越出归档。
- Task 4 完成时尚未接入自动报告；Task 5 的接线记录见下文，Task 6–10 的比较/晋升/重复实验仍未实现。

Task 4 验证：本地扩展测试 411 通过、1 项 Docker 环境跳过；两种 wheel 安装后分别通过 345 项契约、统计、快照、BEAM 与真实重试执行测试，并加载校验全部 5 份 Schema。Mac Python 3.11 与 openGauss237 ARM Python 3.13 的快照验证向量 SHA-256 一致；远端 423 个相关源码和数据文件与本地一致。openGauss237 全量回归 1967 通过、3 项既有 CLI argv NameError 失败；失败集合与修复前 90e3cb1/00dca2c 的 1890 通过、3 项失败一致，无新增失败。实际 Docker reset/probe 测试也在该环境执行。远端日志：/home/fangt/flywheel-task4-90e3cb1/platform-final.log。

PR #37 追加检视修复（207086433、207086537）：两项代码问题均成立。插件 finalize 的终结计时元数据现同时写入 step_attempts，成功/失败均沿正常 CLI 路径验证；既有最终结果、执行判定及业务输出归档不变。质量核对新增 case_passed/case_failed、raw_benchmark_score、benchmark_score 及 full_score_pass_rate，并检查原生 resource_summary.evaluation 副本。二元主分按原生摘要四位小数精度核对，连续主分保留原聚合精度；通过率独立按通过/失败题数核对，不与 BEAM 连续主分混同。无效运行被置 null 的 benchmark_score 不补成 0，保留可复核的原始观察分。提取器版本更新为 snapshot/1.1。

本轮本地专项 161 通过；两种 wheel 安装后各 364 通过并校验全部 5 份 Schema。Mac/ARM 快照验证向量 SHA-256 一致，423 个相关源码和数据文件一致。openGauss237 全量回归 1986 通过、3 项既有 CLI argv NameError 失败，失败集合与 c757e88 的 1967 通过、3 项失败完全一致，无新增失败。远端日志：/home/fangt/flywheel-pr37-review/platform-final.log。

### Task 5 实现口径（2026-12-04）

- 新增只读单 run findings 与独立 Markdown/HTML 片段。findings ID 为 `sha256(kind + "|" + canonical_json(subject))[:16]`，按 ID 排序并合并重复证据；仅继承 profiling 候选的受控操作、阶段、有限非负数值和 supported/hypothesis，不复制自由文本、端点或候选自带建议。未知阶段及不符合部署 ID 格式的组合名只保存哈希。
- 快照须已落盘且与传入值一致；每条 evidence 使用真实归档内相对路径与可解析的 JSON Pointer。显式属于其他 run 的 profiling 报告不发布候选；无 run_id 的旧报告仍兼容。数值冲突、畸形候选、提取器缺失/失败、未冻结协议、无效 trace、无效 run 和评分不完整均保留 data_gap；min_coverage 仅控制告知，完整评分要求仍为 1.0。单 run 不产生提升、回退或晋升结论。
- `analyze_run` 在写 analysis.json 后增加薄接线，原返回对象、评分、故障运行 observed_score 和旧报告主体不变。新快照提取失败仍产出安全的数据缺口；findings 刷新失败清除旧结论，报告显示稳定的缺口模板，不复制异常原文。findings 写前校验并以唯一临时文件原子替换；归档外符号链接不读取、不覆盖。
- 独立只读检视发现的四项问题均经 RED→GREEN 修复：错误 run 的 profiling 候选、刷新失败后的旧 findings、无真实根文件的证据引用、异常组合标签泄露。没有延期的检视项。Task 6–10 和外部 timing/专用多用户提取器仍不在本次范围。
- 对照干净上游 eef3049 的原生成功、无效运行、旧外部归档、profiling 四类归档：analysis 返回值和 analysis.json 完全一致；去掉新增结论片段后，既有 Markdown/HTML 也完全一致。
- 本地 Task 5 / result_analysis 定向 75 项通过；两个入口构建的 wheel 隔离安装后分别 439 项通过，均从安装包加载全部五份 Schema。

本地 macOS 全量：2015 passed、11 项既有失败、1 项 `test_real_docker_reset_and_probe` 因未设置测试镜像而跳过；该真实 Docker 用例在 ARM 执行。这 11 项均在干净 eef3049 上逐项复现，最终失败集合一致。具体失败：

- `tests/test_e2e_stub_run.py::test_stub_run_creates_run_json_and_summary`
- `tests/test_external_entrypoints.py::test_external_runner_missing_output_becomes_failed_summary`
- `tests/test_external_entrypoints.py::test_cli_run_openclaw_import_entrypoint_copy_mode_builds_platform_report`
- `tests/test_external_entrypoints.py::test_external_runner_receives_version_override_env`
- `tests/test_multi_user_replay.py::test_abbreviated_explicit_integration_conflict_is_rejected`
- `tests/test_multi_user_replay.py::test_cli_workload_config_runs_and_analyzes`
- `tests/test_multi_user_replay.py::test_run_cli_accepts_profiling_config_for_multi_user`
- `tests/test_resource_monitor.py::test_resource_monitor_prepares_clusterbench_style_csv_files`
- `tests/test_resource_monitor.py::test_resource_monitor_background_sampling_writes_multiple_rows`
- `tests/test_resource_monitor.py::test_resource_monitor_cpu_sampling_uses_delta_between_snapshots`
- `tests/test_resource_monitor.py::test_resource_monitor_disk_and_network_sampling_use_deltas`

openGauss237（aarch64 / Python 3.13）最终平台全量：2024 passed、3 项既有 CLI `argv` NameError 失败、1 项既有 SyntaxWarning，无 skip。与 eef3049（代码树等同 e348aa1）的 1986 passed / 同样 3 项失败基线比较，失败集合和类型一致，无新增失败；新增 38 项用例均通过。实际 Docker reset/probe 用例在 ARM 执行。两侧 343 个相关源码/数据文件哈希一致；Mac Python 3.11 与 ARM Python 3.13 的快照/findings 验证向量 SHA-256 均为 `fa12ba6bad65c045afae1d90192cb04f799fe904332c60c444a6ef10ef0649fd`。远端最终日志：`/home/fangt/flywheel-task5-eef3049/platform-final-reviewed.log`。测试副本之后只更新本文验证记录，业务源码未改。

### PR #38 检视修复（2026-12-05）

- 检视意见 207154329 的两项及 207154643 均经额外用例确认：纯性能运行漏报正确性缺口、快照清理异常绕过旧 findings 失效处理、仅余旧 profiling 摘要时仍继承 supported 候选。三项都需要处理。
- `performance_only` 的 failed / unavailable / 未执行检查现在生成引用 `/quality/correctness_checks/<index>` 的 data_gap；完全缺少检查也明确告知。检查标识仅保留哈希。已通过的纯性能检查仍不要求质量评分，也不改变原快照 validity、评分或运行判定。
- 快照生成及其失败清理一起纳入 findings 失效保护。快照路径异常为目录时不递归删除该目录；旧 findings 被清除，原分析与报告仍保留并显示缺口。
- findings 使用 profiling 分析器的只读核验结果，重算实际归档并核对旧摘要；原始证据缺失、摘要冲突或归档外符号链接均不发布旧候选。新增 keyword-only `write_reports=False` 供只读核验使用；默认 True 路径维持既有报告写入和错误处理。只读核验不改任何归档文件，代价是额外读取 profiling 证据。
- 正向候选测试改为真实原生请求、阶段、trace 和采集元数据 fixture；覆盖 supported/hypothesis、匿名化与重排去重。新增正确性检查、清理异常、旧摘要重分析和归档外证据用例。
- 本地相关定向 208 项通过；四类归档与干净基线对照，原 analysis 返回值、JSON 及原报告主体均一致。

两种入口重建 wheel 并隔离安装后分别 464 项通过，五份 Schema 从安装包加载校验；包内相关代码与测试副本一致。Mac Python 3.11 / ARM Python 3.13 的真实候选、正确性检查和旧摘要验证向量 SHA-256 均为 `3a7a171c01bdab27ee54ba096350c9ec26bf971e7524d56305a29c701a69434f`，343 个相关源码/数据文件哈希一致。

本轮 openGauss237 最终平台全量：2034 passed、3 项既有 CLI `argv` NameError 失败、1 项既有 SyntaxWarning、无 skip，耗时 318.10s。与修复前 e85b4bd（2024 passed、同样 3 项失败）的失败集合和类型完全一致，新增 10 项用例均通过；实际 Docker reset/probe 已执行。测试后 343 个源码/数据哈希不变，仅追加本验证记录。远端日志：`/home/fangt/flywheel-pr38-review/platform-final.log`。

### PR #38 追加归档边界修复（2026-12-05）

- 意见 207159689、207159773 指向同一问题，实测均成立：`_verified_profile` 的预读边界名单遗漏 `profiling_client_events.jsonl`，导致快照拒绝该归档外符号链接时，findings 仍能读取它并发布 supported 候选。
- 仅在既有校验名单中补上原生客户端事件文件，不改公共事件加载器、评分、运行判定或原分析报告。现有归档边界测试增加该文件；新增用例先失败，再修复通过。
- 本地相关定向 209 项通过；四类归档对照确认原 analysis 返回值、JSON 与旧报告主体保持一致。

两个入口重建 wheel 后隔离安装验证各 465 项通过，全部五份 Schema 可加载校验；包内 findings 源码与测试副本一致。包含原生事件符号链接反例的 Mac/ARM 快照/findings 向量 SHA-256 同为 `2fe2380a1bbc3685aeadf53bfb1d4e8b72ac265e944379a7f8f9ba4534fb53e2`，343 个相关源码/数据文件哈希一致。

本轮 openGauss237 平台全量：2035 passed、3 项既有 CLI `argv` NameError 失败、1 项既有 SyntaxWarning、无 skip，耗时 210.01s。与修复前 4b3b744 的 2034 passed / 同样 3 项失败比较，失败集合和类型完全一致，无新增失败；实际 Docker reset/probe 已执行。测试后源码/数据哈希保持一致，仅更新验证记录。远端日志：`/home/fangt/flywheel-pr38-round2/platform-final.log`。


### Task 6：离线受控比较内核（2026-12-04）

新增 `flywheel/compare.py` 和 `test_flywheel_compare.py`。比较内核提供不可变策略、run/suite/experiment 输入解析、完整 attempt 记账，以及可比性、可靠性、质量非劣效、必需指标保护与七类结论；复用既有快照和统计模块。纯读取与计算，不写归档、不调用部署服务。既有运行、重试、评分、部署、分析及报告入口没有修改；CLI、比较归档与确认链仍由 Task 7 接入，注册表和重复实验由 Task 8–9 实现。

协议冻结、模型及资源、状态证据、题集与分组权重均参与受控条件核对。性能沿用 run→请求两级 bootstrap，质量重抽完整 run 的受信任主指标；保留全部失败与未完成尝试，缺必需指标时不取交集。只有质量、可靠性及必需指标保护均通过、存在主指标提升且策略已预声明时，组合才可 `improved`。边界相等保持未决，三次运行本身不构成显著性声明。

输入去重核对 run 身份、内容、显式组合与故障证据，缺省组合可让位给套件的明确归属，结果不依赖传入顺序。旧 `/1` 实验的计划数保持未知；`/2` 核对每组合的完整轮次网格、唯一 run、套件终态及故障分类。显式 run 列表统计所选尝试，不假定已读取其所属完整实验；需要完整实验分母时应传入实验目录。已有快照位于原始 run 旁时必须匹配其输入文件哈希，独立快照副本可离线使用。缺少快照时只在内存构建，Task 7 负责持久化。声明策略保留原有指标顺序及哈希。

`compare_groups` 返回 `comparison_policy/policy_sha256/method_versions/combinations/total_verdict` 计算结果，Task 7 补齐时间、角色及不可变输入路径等归档元数据。方法版本随结果保存；每组合可有独立策略，但不允许混合 gate 方法版本。

独立只读检视的八类问题均以失败用例确认并修复：旧快照掩盖原始失败证据、`/2` 计划/套件不一致、控制条件与准备状态缺失或冲突、BEAM 权重或质量声明矛盾、重复输入归属冲突、声明策略被重排或漏读、合法服务前缀优化被拒绝、已开始的准备失败被当作未开始。补充用例验证部分故障证据合并的顺序无关性、失败类型不得被清单掩盖及显式 run 计数。没有延期的检视项。

最终验证：本地比较专测 108 passed；扩展 flywheel/既有分析、profiling、失败归档与部署上下文用例 559 passed、1 项 Docker 环境 skip。两种安装入口分别重建 wheel 并安装到隔离目录，各 573 passed，全部五份 Schema 均可加载并校验，安装包比较模块字节与最终测试源码一致。native、invalid、legacy、profiling 四类历史归档与干净 eef3049 对照：分析 API 返回值和 analysis.json 一致，既有 Markdown/HTML 部分保持一致（仅保留 Task 5 已有的结论区）。

openGauss237（aarch64 / Python 3.13）最终平台全量：2143 passed、3 项既有多用户 CLI `argv` NameError 失败、无 skip，耗时 261.02s。与起点 2362aef（代码树等同 862f93f，2035 passed / 同样 3 项失败）的失败集合和异常类型一致，新增 108 项全部通过；实际 Docker reset/probe 用例已运行。345 个源码/数据文件哈希在传输及最终测试后保持一致；Mac Python 3.11 与 ARM Python 3.13 比较向量 SHA-256 均为 `524e3553ec9b8cc3888fd487b424ea8619d09bdc8414f00ea3216f8606186918`。远端日志：`/home/fangt/flywheel-task6-2362aef/platform-final-reviewed.log`。本任务不修复已有无关 CLI 失败，不作真实性能提升声明。最终测试后只补充验证文档，业务源码未改。


#### PR #39 检视修正

检视提交 `204533d` 的三项意见均经失败用例确认：耗时列表非空不足以证明覆盖全部请求；归档策略合并会忽略显式指定的默认阈值；清单未同步时可能漏计快照中已开始的 attempt。

- 快照性能指标新增可选 `duration_count`，记录截断前有效耗时数，提取器版本升至 `snapshot/1.2`。请求 `count`、成功率、QPS 和百分位数计算保持原义。比较核对采样前耗时数、总请求数、保留样本数和截断标记；有缺口时必需门槛及相应指标保持未决，保留描述性点值并撤去其 CI。旧未截断快照可由完整样本数证明覆盖；旧截断快照缺少此证据时不宣称提升。Schema 字段可选，历史快照仍可加载。
- `CompareOptions` 区分未指定和显式指定的阈值，默认数值和不可变接口不变。只有调用方显式提供的字段覆盖归档策略，数值恰好等于默认值也会生效；全局和分组覆盖遵循同一合并规则，并按实际策略重新核对预声明哈希。
- attempt 记账同时读取清单与快照的开始证据。清单仍为 planned/not_started、但快照已开始且终态未核实的轮次计入 attempted 与 unknown_failures，不因漏同步消失，也不被当成完整成功运行。

测试同时修正了比较 fixture 原来“100 次请求仅保留 1 条未截断耗时”的不完整前提，完整正例改为 1 次请求对应 1 条耗时，并单独覆盖缺耗时、合法截断、截断前仍缺耗时、历史兼容和部分策略覆盖。修改限于 flywheel 比较、快照元数据、相应 Schema/测试及本文；现有 CLI、运行/重试、评分、部署、分析和报告入口未改。

本轮验证：比较/快照/Schema 专测 341 passed；本地扩展 577 passed、1 项 Docker 环境 skip。两个入口重建并隔离安装的 wheel 各 591 passed，五份 Schema 校验通过，修改模块及 Schema 的包内字节与最终源码一致；四类历史归档的分析 API/JSON 和既有报告内容对照不变。

openGauss237 全量为 2161 passed、3 项既有失败、1 项既有 SyntaxWarning、无 skip，242.29s；与修复前 `204533d` 的 2143 passed / 同样三项失败比较，失败集合及 `argv` NameError 类型完全一致，新增 18 项全部通过。既有失败为 `tests/test_multi_user_replay.py::test_abbreviated_explicit_integration_conflict_is_rejected`、`tests/test_multi_user_replay.py::test_cli_workload_config_runs_and_analyzes`、`tests/test_multi_user_replay.py::test_run_cli_accepts_profiling_config_for_multi_user`，均定位于未修改的 `cli.py:1103`。实际 Docker reset/probe 已执行。345 个源码/数据哈希在传输及测试后均匹配，Mac/ARM 比较向量均为 `ae434410a4be63093d8c90cdf303da378a07117b80cbc2cc13bfa086bdf1ae03`。远端日志：`/home/fangt/flywheel-pr39-review/platform-final.log`。最终测试后仅追加验证记录，业务源码未变。


#### PR #39 第二轮检视修正

复检 `ac0fb5f` 的意见 `207215546` 已复现：两侧均有三轮有效运行时，额外工具故障只存清单行可判提升，补存缺少协议的失败快照却变为不可比。原因是固定条件检查使用了全部快照，而非实际参与数值计算的运行。

比较只以参与计算的有效 run 核对固定协议、硬件、采集方式和 variant；结果中的 workload/baseline key 也优先从这些运行选取代表证据，无有效运行时保持原有快照回退。全部输入仍校验身份、内容与完整性，失败尝试仍保留在故障分母和 excluded_runs，不改变故障分类及可靠性门槛。没有改动快照提取、Schema、统计方法或现有运行/评分/部署/分析入口。

六个新增用例覆盖两侧分别附加工具、系统、未知故障，核对仅有清单与补存失败快照时结论、数值、故障计数和基线身份一致：工具故障在有效数据充分时不制造不可比；系统故障仍判回退；未知故障仍未决。新增六项均先复现失败，再修复通过；比较专测 131 passed，本地扩展 583 passed、1 项 Docker 环境 skip。两个安装入口的 wheel 各 597 passed，全部五份 Schema 可加载校验，安装包比较模块字节与最终源码一致；四类历史归档 API/JSON 和既有报告内容对照不变。

本轮 openGauss237 全量：2167 passed、3 项既有多用户 CLI `argv` NameError 失败、1 项既有 SyntaxWarning、无 skip，236.16s。与 `ac0fb5f` 的 2161 passed / 同样三项失败比较，失败集合和异常类型完全一致，新增六项均通过；实际 Docker reset/probe 已执行。既有失败仍为 `tests/test_multi_user_replay.py::test_abbreviated_explicit_integration_conflict_is_rejected`、`tests/test_multi_user_replay.py::test_cli_workload_config_runs_and_analyzes`、`tests/test_multi_user_replay.py::test_run_cli_accepts_profiling_config_for_multi_user`，均定位于未修改的 `cli.py:1103`。345 个源码/数据哈希在传输与测试后均匹配；Mac/ARM 比较向量仍为 `ae434410a4be63093d8c90cdf303da378a07117b80cbc2cc13bfa086bdf1ae03`。远端日志：`/home/fangt/flywheel-pr39-round2/platform-final.log`。最终测试后仅补充验证记录，业务源码未变。


### Task 7：不可变比较归档、候选确认及报告

新增 `compare` CLI、离线重算 API、全新候选确认、跨 run findings 和独立 HTML。`archive.py` 承担归档 IO，`compare.py` 仅增加延迟委托入口；原比较判定内核不变。解析器保留快照的原始绝对位置用于拒绝悬空符号链接，避免持久化缺失快照时向原 run 之外写入。既有运行、重试、评分、部署及单 run 分析入口保持原逻辑。

比较目录完整保存两侧快照、原始 attempt/计划数/策略、实际选用参数、UTC 时间、角色、身份和方法。内部 `inputs/groups.json` 受输入 SHA 保护，保留原始故障证据以避免重算时丢失冲突原因，同时绑定比较身份与时间；文件不保存 source_ref 或原目录路径。输入路径禁止符号链接、父目录段和越界，发布前用最终冻结字节实际重算，再原子重命名；不在重算后改写完成时间。哈希用于归档内部一致性，不能代替可信存储或外部签名来认证被整体改写的归档。

`--confirm-of` 复制 discovery 的 manifest 和已列输入，复用其基线/逐 key 注册表和冻结策略。候选须使用全新 ID，全部提供的启动/结束证据必须晚于 discovery 完成且不在未来，完整数值 run 必须已结束并满足最小重复数、控制及准备证据。原 discovery 与新候选的预声明策略哈希、协议和候选 variant 必须一致，部署/配置/镜像身份不能缺失。确认是共享基线的新候选重复，报告明确提示其不等于独立双侧 A/B。

共享输入拒绝文本型业务 case/group ID 和不符合提取器约定的版本标签，保留原 SHA 而不静默改写统计输入；原生匿名 SHA 和公开序号型合成 ID 可用。注册表 current/history 中的快照执行相同检查。候选单 run findings 先根据原归档重新生成核验，只冻结比较需要的瓶颈记录和固定建议模板；回放再次检查内容寻址、run 归属、允许的字段及证据形状。原始 profiling 轨迹留在私有归档，复核其来源仍需保留原轨迹。

跨 run findings 仅在全部实际门槛通过时输出 improvement。重复瓶颈按最弱 confidence 合并，冲突数值置 null，证据排序去重，结果不依赖来源顺序。HTML 显示单侧质量上下界、双侧性能区间、全部门槛和失败分母；p50 为描述性观察，只有 p95 使用对应保护门槛和 verdict。包版本变化保留为来源信息，只要 gate 算法后缀及 quality/latency/snapshot 方法一致仍可重算，算法版本改变则拒绝。

本任务仍不接入 Task 8 的注册表查询/晋升及并发或陈旧 SHA 检查，`--against-baseline` 的实际查询在 Task 8 实现；已引用的注册表文件可离线复制和重放。Task 9 repeat 写入、Task 10 闭环验收、外部 timing 和专用多用户提取器不在本次范围。独立只读检视已完成，所有确认的问题集中经 RED→GREEN 修复，没有延期的检视项。

本地扩大验证：758 passed、1 项 Docker 环境 skip。两个入口构建的 wheel 各自隔离安装后 672 passed，全部五份 Schema 可加载并校验，新增归档模块及改动模块与测试源码字节一致。四类 native/invalid/legacy/profiling 归档与旧基线比较，analysis 返回值和 JSON 相同，原 Markdown/HTML 内容相同（除 Task 5 新增结论区）。improved/mixed/inconclusive 三类 HTML 已打开检查，p50 描述性标注已在浏览器复核。

openGauss237（aarch64 / Python 3.13）最终平台全量：2242 passed、3 项既有多用户 CLI `argv` NameError 失败、1 项既有 SyntaxWarning、无 skip，400.53s。与 `60b8f28`（平台代码树等同已验证的 `5b815e4`）的 2167 passed / 同样三项失败比较，失败集合和类型一致，新增 75 项用例全部通过。既有失败仍为 `tests/test_multi_user_replay.py::test_abbreviated_explicit_integration_conflict_is_rejected`、`tests/test_multi_user_replay.py::test_cli_workload_config_runs_and_analyzes`、`tests/test_multi_user_replay.py::test_run_cli_accepts_profiling_config_for_multi_user`，定位于原有 CLI 逻辑，本任务未修改该逻辑。实际 Docker reset/probe 已执行。423 个源码/数据文件（其中平台文件 348 个）在传输及测试后均匹配；Mac Python 3.11 / ARM Python 3.13 的 discovery/confirmation 归档与重算向量 SHA-256 均为 `a60c47723417ad6f5f4772aa8d3aa220cd28159bb291b11980ab1fc4d9b19d4b`。远端最终日志：`/home/fangt/flywheel-task7-60b8f28/platform-final.log`。最终测试后只更新本验证记录，业务源码未变。

#### PR #40 检视修复

针对 `7bed505` 的检视意见 `207285993`、`207285995` 均经复现确认需要处理。只修改两个飞轮模块及对应测试：策略合并记录用户实际提供的指标列表，在每组合归档策略上覆盖显式参数；重申主指标或主/必需指标不再重置未传入的阈值，主指标推导的默认必需集合也不再覆盖归档中的其他必需指标。没有归档策略时仍保留原指标推导方式，显式传入默认阈值仍作为覆盖，并按原规则标为非预声明。

确认遍历全部候选 attempts 时，同时核对对应快照中提供的 `execution.ended_at`，约束其晚于 discovery 完成、不早于任一已提供启动证据、且不晚于本次比较完成；归档创建与离线重放共用校验。被排除的 harness_failure 快照不再绕过该校验。被排除失败缺少结束时间仍可保留，数值参与者必须有完整时间；故障分母、最少完整 run 数和既有 harness/system/unknown 规则不变。CLI、运行、重试、评分、部署、Schema、提取器和报告逻辑均未修改。

新增 12 项用例，覆盖非默认归档阈值下重申指标的策略/hash/verdict 一致、显式默认阈值覆盖、保留其他必需指标，以及失败快照未来/逆序/缺失/合法结束时间的创建与重放。首次 RED 为 8 failed / 4 passed；补强的“结束仍晚于 discovery、却早于自身启动”两项用例也在隔离的旧 `7bed505` 源码上确认失败。最终本地扩大测试 770 passed、1 项 Docker 环境 skip；两个 wheel 各 684 passed，全部五份 Schema 可加载并校验，安装源码等于测试源码。四类旧归档的分析 API、JSON 和原报告内容兼容验证通过；Mac/ARM 归档重算向量仍为 `a60c47723417ad6f5f4772aa8d3aa220cd28159bb291b11980ab1fc4d9b19d4b`。

本轮 openGauss237 最终平台全量：2254 passed、3 项基线既有 CLI `argv` NameError 失败、1 项既有 SyntaxWarning、无 skip，355.04s。与 `7bed505` 的 2242 passed / 同样三项失败比较，新增 12 项用例全部通过，失败名称及类型一致。三项既有失败为 `tests/test_multi_user_replay.py::test_abbreviated_explicit_integration_conflict_is_rejected`、`tests/test_multi_user_replay.py::test_cli_workload_config_runs_and_analyzes`、`tests/test_multi_user_replay.py::test_run_cli_accepts_profiling_config_for_multi_user`。实际 Docker reset/probe 已执行；423 个源码/数据文件（348 个平台文件）在测试后与本地匹配。远端日志：`/home/fangt/flywheel-pr40-review/platform-final.log`。此前生成的 improved/mixed/inconclusive 三份 Task7 归档用修复后代码重算，结果与原记录完全一致。最终测试后只补充验证记录，业务源码和测试未再修改。


### Task 8：固定策略注册表与确认后晋升（2026-12-07）

新增 `flywheel/baseline.py` 与注册表测试，接通 `compare --against-baseline` 和 `baseline promote/show/list`。注册表路径按显式参数、`MEMORY_BENCH_BASELINE_DIR`、`<cwd>/baselines` 顺序解析；文件可随仓库共享，不新增 gitignore 条目。读取时验证 Schema、key、当前/历史策略哈希、快照身份及当前完整受控证据。普通运行、评分、重试、部署及单 run 分析逻辑不变。

force 仅作初始化或明确重置，要求非空 reason，记录 `initialization/reset`、`forced=true`、`compare=null`。仍要求冻结上下文、硬件标签和 facts、相同固定条件和 variant、可核验模型及状态、完整质量/正确性证据、每个必需指标完整样本与成功率、至少 min_runs 和零 system/unknown failure。成功率沿用现有按完整请求计数加权的 cohort 语义，每个参与 run 的数据均须完整。质量完整性复用现有 helper 的已验证 bounds/正确性检查，不把自比较的统计判定当作优化证明。mock-fixed 拒绝；可验证的其他模式按各自 workload key 管理，不把重放结果解释为 live-model 性能。

普通晋升只接受 confirmation，逐组合核对 discovery 与 confirmation 均 improved/replicated、预声明策略及全部门槛。每一期输入的起止证据以该比较冻结的 completed_at 为上界，不能靠更晚的晋升时间补救提前确认；初始化/重置以当前时间为上界。额外核对 protocol 与快照归档执行并发一致、依赖模型证据非空、明确采集来源与实际来源一致。这些新增晋升条件在注册表层执行，保留旧比较与归档重算行为；比较 improved 本身不保证晋升资格。

基线查找按 workload key 缓存一次原文件读取，逐 key 固定原始字节/SHA 和完整快照；缺硬件声明报输入错误，声明完整但没有文件记 `no_baseline/inconclusive`。可选的内部 lookup 元数据受 group manifest 哈希保护；重算时核对状态与原注册表文件、快照、完整 attempts 的绑定。有效的 Task7 旧格式继续读取。相同 workload 的多个组合可共享一份基线输入及原文件，借助私有 registry-key 绑定允许基线别名；候选及普通显式比较仍保留原组合归属约束。多组合晋升须显式选择，force 同 key 不同 variant/policy 在写入前拒绝。

每 key 使用本地 POSIX 文件锁，在锁内重新读取当前 SHA、确认归档及 gates，再以独有临时文件、fsync、os.replace 更新。多 key force 按 key 顺序取锁，并在任何写入前完成预检；每个文件原子替换，不宣称跨 key 崩溃事务或跨 clone/git 并发事务。当前记录只含确认候选的完整快照与完整源清单，组合/round 原样保存，计算时才映射到所查组合。旧 current 进入 history，保留旧策略及哈希，按历史清单决定参与/排除项；去掉 samples_ms 和现有历史 Schema 未定义的可选 duration_count，完整证据仍在旧 comparison.inputs。用户名只读取 git user.name，无效或取不到则 unknown，不读取邮箱。

一次独立只读检视发现四项 Important，已用 10 个失败用例复现并集中修复：固定条件矛盾、冻结时间上界、清单单独标记故障的历史身份、同 key 合并后组合来源丢失。没有 Critical 或延期的 Minor，不进行二次检视。Task9 repeat/lifecycle、Task10 真实性能闭环验收以及设计排除的外部 timing/专用多用户提取器不在本次范围；哈希校验不代替对恶意整体改写的外部认证。

最终本地扩大验证 840 passed、1 项 Docker 环境 skip；注册表专项 70 passed。与起始 fd4057d 的 native/invalid/legacy/profiling 四类归档对照，分析 API、JSON、完整 Markdown/HTML（含既有结论区）完全一致；此前 improved/mixed/inconclusive 三份 Task7 归档重算不变。Mac Python 3.11 / ARM Python 3.13 的完整注册表周期验证向量均为 `2c825b6841cdea6b5375aa46c1a1dc4fa06163ec304494d9dbf67742ee88922c`，旧比较向量仍为 `a60c47723417ad6f5f4772aa8d3aa220cd28159bb291b11980ab1fc4d9b19d4b`。功能成功路径来自确定性 fixture，不代表真实优化测量通过。

最终两个安装入口分别构建并隔离安装 wheel，各 754 passed，全部 5 份 Schema 可加载校验；安装后的相关模块与最终源码逐字节一致。openGauss237 全量 2324 passed、3 项既有 CLI `argv` NameError、1 项既有 SyntaxWarning、无 skip，耗时 611.79 秒；失败节点及异常类型与起始 fd4057d（树同已测 96dc691）的 2254 passed/同 3 项失败完全一致，新增 70 项均通过，实际 Docker reset/probe 已执行。425 个源码/数据文件在测试后与本地哈希一致，其中平台文件 350 个；测试后仅更新本计划验证记录。

### Task 9：协议驱动重复实验与自动比较（2026-12-07）

新增严格正整数 repeat 和可空 API/CLI 覆盖、逐组合×轮次预定清单、每轮独立 suite、逐轮状态准备与固定策略自动比较。默认仍运行一轮，原有 run/评分/分析入口保持；suite_dir 及 ExperimentResult.suite_dir 指向第一轮，新增 suite_dirs。/2 清单保留 planned/running/终态、完整故障分类、准备结果和 UTC 时间，suite 同步提供完整 attempts，/1 继续按历史未知证据读取。

策略在任何候选工作负载开始前固定：普通比较复制可能匹配 workload 的原注册表字节；确认复制 discovery 已验证 manifest 的固定输入。完整协议/key 须在原生 CLI 冻结实际题集与 judge 后才能确定，因此先按 benchmark/dataset/hardware/model/integration/topology 预选所有可能策略，歧义时拒绝猜测，结束后按完整 key 查找。不同组合分别存策略及哈希；无基线或比较错误独立归档，不改变 workload 状态，不自动启动确认或晋升。实验 /2 的 suite_dirs 采用 cwd 相对路径以支持复制整棵 runs 树，旧 suite_dir 接口保持。

独立检视复现两项 Critical 和三项 Important，均通过失败用例后集中修复：固定原部署配置路径/哈希与容器等不可变身份，逐轮在原锁内核对，日志读取及清理也有同一身份和锁保护；一次排他保留完整计划的所有 run 目录，拒绝目录/链接冲突，仅回收本调用仍为空的目录；环境绑定及启动器错误先记账并结构性停止；保留原始 system/unknown 故障，二次归档错误不降级；130/-SIGINT/KeyboardInterrupt 即使伴随后置 probe 失败也停止剩余计划。普通 run_deployment/undeploy 的新增身份参数默认关闭，既有调用保留原行为。仍保留原生每轮漂移检查，编排层只部署及验证一次，代价为重复就绪读取。

功能 fixture 已覆盖三轮初始化、完整 discovery、全新 confirmation、人工晋升及跨目录读取；第二轮 reset 失败保留 planned=3/attempted=3/completed=2/system_failures=1，结论 regressed；旧 YAML 无策略仍可运行但不能晋升。新故障分类较旧行为保守，未知故障将明确阻止晋升；同名替换或身份变化要求重新开始实验，不静默复用。

本地检视后重点回归 340 passed；初轮全量 Mac 的 11 项失败已全部在干净起始 3b6a0e1 复现。最终 openGauss237 全量 2371 passed、3 项既有 CLI argv NameError、1 项既有 SyntaxWarning、无 skip，714.29 秒；失败节点与全部三个异常类型均与干净起始 3b6a0e1（树同已测 249a863）的 2327 passed/同 3 项失败一致，新增 44 项通过，实际 Docker reset/probe 已执行。完整 Mac 2362 passed/同 11 项基线失败/1 项 Docker 环境 skip，两个安装入口 wheel 各 925 passed/1 项 Docker 环境 skip，全部 5 份 Schema 可加载校验且相关模块与最终源码逐字节一致。测试后 539 个文件哈希保持一致，随后仅刷新本计划验证文字。四类旧分析 API/JSON/完整 Markdown/HTML 与干净起始提交一致；Mac/ARM 重复实验清单向量 `aa27e59c831a45d901c06b0c58ad860cf5d7c86d4f2aae5fd6cd20171574be09` 一致，旧基线周期向量 `2c825b6841cdea6b5375aa46c1a1dc4fa06163ec304494d9dbf67742ee88922c` 不变。唯一延期 Minor 是新增测试中的冗余 monkeypatch 设置和空行，仅影响可读性。无快照时保留清单并独立记录比较失败，不猜基线 key；不重评未变更统计算法，不宣称真实模型优化或跨机真实验收，Task10 继续待做。跨 clone 协调、恶意整体改写的外部认证不属于本地锁/哈希保证；归档分析失败的后续处理已按 PR #42 检视修复调整，见下文。


### PR #42 第一轮检视修复（2026-12-07）

针对起始提交 `4075f74` 的四项检视意见：运行层记录独立的 `analysis_error_type`，编排层不重试该失败归档，保留原故障分类并继续后续轮次及自动比较；摘要先按本轮计划 run ID 匹配，再检查唯一性，排除同部署的其他运行及无效摘要；中断清理只在尚无故障分类时推断，保留已确认的 `system_failure/service_state_changed`。

新建部署、结束后清理且 repeat > 1 的实验，在部署锁内持有代理审计根目录的实验级独占认领，并创建各 run 的单次认领视图；视图链接同一代理的实时数值审计文件，按各自起止偏移采集。独立运行、其他实验及相同 run 的重复认领均不允许，已有认领不删除。普通运行、已有部署及显式外部采集来源保持原行为。视图建立失败时通过现有 best_effort 记录诊断并禁用本轮代理采集，继续工作负载，不退回可能属于其他 run 的审计窗口。

补丁中的 12 项失败用例及补齐的重复代理采集用例，共 13 项，已在干净 `4075f74` 上实际复现；新增统计故障不阻断工作负载的用例也经过 RED → GREEN。最终新增 16 项覆盖上述问题、真实 HTTP 代理逐轮 LLM/Embedding 隔离、独立运行与其他实验的认领保护。四类旧分析返回值、analysis.json、完整 Markdown/HTML 报告与干净起始版本相同。

Mac 最终全量：2378 passed、11 项既有失败、1 项 Docker 环境 skip、5 项既有 /proc 相关告警，295.70 秒；11 项失败已全部在干净 `4075f74` 上逐项重跑复现，最终失败集合完全一致：

- `tests/test_e2e_stub_run.py::test_stub_run_creates_run_json_and_summary`
- `tests/test_external_entrypoints.py::test_external_runner_missing_output_becomes_failed_summary`
- `tests/test_external_entrypoints.py::test_cli_run_openclaw_import_entrypoint_copy_mode_builds_platform_report`
- `tests/test_external_entrypoints.py::test_external_runner_receives_version_override_env`
- `tests/test_multi_user_replay.py::test_abbreviated_explicit_integration_conflict_is_rejected`
- `tests/test_multi_user_replay.py::test_cli_workload_config_runs_and_analyzes`
- `tests/test_multi_user_replay.py::test_run_cli_accepts_profiling_config_for_multi_user`
- `tests/test_resource_monitor.py::test_resource_monitor_prepares_clusterbench_style_csv_files`
- `tests/test_resource_monitor.py::test_resource_monitor_background_sampling_writes_multiple_rows`
- `tests/test_resource_monitor.py::test_resource_monitor_cpu_sampling_uses_delta_between_snapshots`
- `tests/test_resource_monitor.py::test_resource_monitor_disk_and_network_sampling_use_deltas`

openGauss237 最终全量：2387 passed、3 项既有 CLI `NameError: name 'argv' is not defined`、无 skip，714.72 秒；失败节点及三个异常均与干净 `4075f74` 上重跑的上述三个 `test_multi_user_replay.py` 用例完全一致，新增 16 项通过。运行时启用了 `MEMORY_BENCH_TEST_DOCKER_IMAGE=workload-mem0-http:4b61c5d-mem0ai2.2.1`，实际 Docker reset/probe 验证未跳过。539 个文件在两端均按冻结清单校验，测试后仅补充本开发计划的验证文字；默认单轮、独立运行和既有分析/晋升门槛无新增回归。本次未重新构建 wheel，未修改打包配置、依赖、Schema 或评分/比较公式。


### Task 10 实现与验证（2026-12-07）

基于已合入 PR #42 的 `24d4ac826ff14b8c0d56403138ad536b5caf4c7f`，分支 `codex/optimization-flywheel-task10`。仅新增 `test_flywheel_e2e.py` 和[操作指南](../../optimization-flywheel-phase1.md)，更新 README、部署说明与本计划。业务模块、公共接口、Schema、依赖和打包配置与起始提交完全相同，不提交 runs 或团队 baseline。

13 项新增集成验收全部通过：9 次原生归档分析串联 CLI E0 force 初始化、E1 discovery、全新 E2 confirmation 和人工晋升；确认 current 仅含 E2、历史样本裁剪且旧策略保留。四题新增错（McNemar p=.0625）、连续分数净降 .041、缺 recall、十轮九次系统失败、digest/judge/资源/facts 漂移、事后策略、候选复用及失败 E2 均被对应门槛拒绝，注册表不变。五类 Schema、比较的输入元数据和新增 HTML 结论区均扫描唯一业务文本/凭据/URL/文本 case ID/邮箱标记；署名例外使用受控安全 Git name。reason 与 git user.name 不自动进行敏感内容识别，指南明确共享及历史副本须人工确认可公开。

晋升后删除原 run、registry、原 discovery/confirmation 目录，复制的 confirmation 只依赖 inputs 重算，并在切换 cwd 后与原结果完全相同。功能耗时、模型和评分均为 fixture，不能当作真实优化测量。

针对已有实现的验收不为制造 RED 改业务：仅在隔离源码副本中强制放行质量门槛，3 项质量反例实际失败。一次独立只读检视（gpt-6.2-astra）指出候选复用先被时间门槛拒绝、digest 同时带 unverified 两项测试归因问题；集中收紧后，绕过 ID/digest 检查时旧两项通过、修正后的两项均失败，正常实现 13 项通过（22.45 秒）。隐私文案因潜在误共享风险重评为 Important 并修正；没有修改生产实现，也未做二次检视。

聚焦回归 914 passed、1 项 Docker 环境 skip（220.48 秒），修正后的新增文件另行 13 passed。Mac 最终全量 2396 passed、13 项既有失败、1 项 Docker 环境 skip、5 项既有 /proc 告警（324.53 秒）。openGauss237 最终全量 2405 passed、5 项既有失败、1 项既有 SyntaxWarning、无 skip（736.83 秒）；实际启用 `MEMORY_BENCH_TEST_DOCKER_IMAGE=workload-mem0-http:4b61c5d-mem0ai2.2.1`，Docker reset/probe 已执行。全部失败节点已在干净 `24d4ac8` 逐项重跑复现，集合相同；ARM 三项为既有 CLI argv NameError，两项为部署 CLI SystemExit(1)，不能将两项额外失败说成 /proc 问题。节点如下（ARM 为其中部署 CLI 与 multi_user_replay 共 5 项，Mac 为全部 13 项）：

- `tests/test_deployment_cli_integration.py::test_deploy_status_run_undeploy_commands`
- `tests/test_deployment_cli_integration.py::test_pooled_deploy_run_and_undeploy_commands`
- `tests/test_e2e_stub_run.py::test_stub_run_creates_run_json_and_summary`
- `tests/test_external_entrypoints.py::test_cli_run_openclaw_import_entrypoint_copy_mode_builds_platform_report`
- `tests/test_external_entrypoints.py::test_external_runner_missing_output_becomes_failed_summary`
- `tests/test_external_entrypoints.py::test_external_runner_receives_version_override_env`
- `tests/test_multi_user_replay.py::test_abbreviated_explicit_integration_conflict_is_rejected`
- `tests/test_multi_user_replay.py::test_cli_workload_config_runs_and_analyzes`
- `tests/test_multi_user_replay.py::test_run_cli_accepts_profiling_config_for_multi_user`
- `tests/test_resource_monitor.py::test_resource_monitor_background_sampling_writes_multiple_rows`
- `tests/test_resource_monitor.py::test_resource_monitor_cpu_sampling_uses_delta_between_snapshots`
- `tests/test_resource_monitor.py::test_resource_monitor_disk_and_network_sampling_use_deltas`
- `tests/test_resource_monitor.py::test_resource_monitor_prepares_clusterbench_style_csv_files`

两端完整 541 个文件按冻结 SHA-256 清单核对，测试后源码无变化，随后仅补充本计划验收文字。不重新构建 wheel，打包及运行模块无任何改动。

执行裁定：judge/资源的固定协议改变会生成新 registry key，lookup 无原 key 时为 no_baseline；本次用显式 E0/E1 对照检验 precise fixed_conditions_mismatch/incomparable，不强行沿用旧 key。按 §4 放行标准区分、复现并披露既有失败，不借 Task10 修改无关实现。统计/部署/注册表契约不变；本地锁不提供跨 clone 事务，哈希不认证恶意整体重写。保留共享工作区供 PR 反馈和既有证据复核，不清理其他任务产物，代价是本地忽略目录占用。

延期 Minor：缺 recall 验收未同时展示 ingest 提升且两个指标均 required 的完整场景（既有 test_flywheel_compare 已覆盖；代价为本次集成案例较窄）；指南未显式列出 mock-fixed 连 force 也拒绝及逐服务 CPU/内存完整性清单（既有硬门槛仍拒绝，代价为操作预检提示不够完整）。无延期的 Important/Critical。

真实验收状态：已在 openGauss237 做能力预检及隔离 Docker/自动化验收，未重用、重置或修改其他 live 部署。检查的 12 份内置部署示例中，没有同时声明硬件标签、受控状态、完整 policy 和模型控制的现成配置；本次未指定已核实的真实候选改动或机器 B。因此真实模型 E0/E1/E2 收益、真实 improved/晋升及同规格第二台机器验收明确仍待验收，符合 Step4。工程闭环与自动化测试完成不等于实测收益成立，后续必须按指南提供真实证据再晋升。
