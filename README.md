# Memory Benchmark Platform

`memory_bench_platform` 是一个面向记忆系统和 Agent 工作流的 benchmark 测试底座。它的核心目标不是重新实现每个 benchmark 或 Agent，而是提供统一的编排、Skill 装载、执行归档、资源采样、结果分析和 HTML 报告能力，让 LoCoMo、LongMemEval、OpenClaw、OpenViking 等不同对象可以用同一套测试入口接入和复用。

如果当前 Python 环境曾单独安装过 `locomo-test-kit` 或 `memory-bench-platform`，请先卸载旧包，避免升级后 `memory-bench` 仍加载旧版平台，或 `locomo-test` 绕过 `--enable-legacy` 检查。全新环境可跳过这一步。

```bash
python3 -m pip uninstall -y locomo-test-kit memory-bench-platform
```

在同一 Python 环境中，从仓库根目录一次安装平台和 LoCoMo 执行层：

```bash
python3 -m pip install -e .
memory-bench --help
```

LoCoMo 远程执行和官方小样本补评使用仓库随附的执行层。请从仓库根目录安装，单独安装平台子包不再提供 `[locomo]` 可选依赖。

新评测请使用 [memory-bench](examples/README.md)。旧版 [locomo-test](locomo_test/README.md) 独立入口默认关闭，平台内部调用无需手动开启。

## 系统定位

平台定位为“中心编排器 + 双侧 Skill 插件 + 统一结果闭环”。

- 对 benchmark：统一样本发现、任务展开、执行入口、评分入口和结果字段映射。
- 对 Agent：统一健康检查、执行命令、输入输出协议、日志和 artifact 采集。
- 对 memory backend：统一版本记录、运行参数、写入/检索诊断、资源和耗时统计。
- 对使用者：统一 `run` 入口、统一 run 目录、统一 JSON/HTML 报告。

第一阶段优先解决工程对接问题：让不同 benchmark、不同 Agent、不同记忆系统可以稳定跑起来，并留下足够诊断证据。评分细节、硬件调度和研究型指标可以逐步增强，但不应让平台核心长出大量 benchmark/agent 特判。

## 设计理念

- 平台核心保持薄：只负责加载 Skill、生成计划、驱动执行、采集证据、归档结果和生成报告。
- 特性下沉到 Skill：benchmark、agent、memory backend 的差异通过目录型 Skill 描述和脚本实现。
- 统一到执行层：平台统一 `Run / Case / Step / Trace / Metric / JudgeResult` 等执行对象，具体 benchmark 的数据格式和评分逻辑由 Skill 或外部 runner 适配。
- 结果闭环优先：一次正式 run 至少应包含原始日志、结构化结果、资源采样、阶段耗时、评分结果、分析 JSON 和 HTML 报告。
- 诊断不污染评测：smoke、probe、consistency check 用于阻断明显坏链路或定位问题，不应替代正式 benchmark 结果。
- Python 先行，兼容未来 Go：目录、manifest、run archive、JSON schema 和命令行协议都按跨语言可读格式设计。

## 整体架构

```text
                   +-----------------------------+
                   | memory_bench_platform CLI   |
                   | plan / validate / run       |
                   +--------------+--------------+
                                  |
                                  v
                   +-----------------------------+
                   | Platform Core               |
                   | loader / planner / executor |
                   | monitor / reporter / store  |
                   +------+----------+-----------+
                          |          |
          loads benchmark |          | loads agent / memory / smoke / analysis
                          |          |
                          v          v
          +-------------------+    +-------------------+
          | Benchmark Skill   |    | Agent Skill       |
          | LoCoMo            |    | OpenClaw          |
          | LongMemEval       |    | Generic CLI       |
          | OVTest            |    | Hermes            |
          +---------+---------+    +---------+---------+
                    |                    |
                    |                    v
                    |          +-------------------+
                    |          | Memory Skill      |
                    |          | OpenViking        |
                    |          +---------+---------+
                    |                    |
                    v                    v
          +----------------------------------------+
          | Native workflow or external runner     |
          | cases / steps / locomo_test / scripts  |
          +-------------------+--------------------+
                              |
                              v
          +----------------------------------------+
          | Run Archive                             |
          | run.json / records / logs / artifacts  |
          | reports / monitor / timing / analysis  |
          +----------------------------------------+
```

## 核心组件职责

| 组件 | 职责 |
| --- | --- |
| `cli.py` | 对外命令入口，支持 skill 列举、校验、计划生成、run、smoke、score、analyze。 |
| `loader.py` / `manifests.py` | 发现并加载目录型 Skill，解析 manifest，校验 Skill 元数据。 |
| `planner.py` | 根据 benchmark、agent、memory backend、hardware profile 生成执行计划。 |
| `integration.py` | 串联 Skill 能力，解析 benchmark entrypoint，执行外部 runner 或 smoke。 |
| `workflow.py` / `workflow_operators.py` | 执行平台原生 case/step workflow，分发 Agent、Shell、HTTP、Memory 和 Poll Operator。 |
| `workflow_inputs.py` | 校验 Step 顺序和引用，并在运行时解析 `$ref`、`$template` 输入。 |
| `resource_monitor.py` | 采集 CPU、进程级内存、IO 等资源数据，并写入 `artifacts/monitor/`。 |
| `storage.py` | 建立标准 run 目录，写入 `run.json`、`records/`、`logs/`、`reports/`。 |
| `result_analysis.py` | 对 run 结果做二次分析，生成 `analysis.json`、`analysis.md`、`run_report.html`。 |
| `external_report_import.py` | 将外部 benchmark runner 的结果导入平台统一结果结构。 |
| `adapters/` 和 `*_bridge.py` | 承接具体外部系统的桥接逻辑，例如 LoCoMo/locomo_test 结果、耗时和诊断导入。 |

## Skill 体系

Skill 是平台的插件边界。每个 Skill 是一个目录，通常包含：

```text
skills/<type>/<skill-id>/
  SKILL.md          # 人可读说明：适用场景、运行假设、调试方法
  manifest.yaml     # 机器可读配置：id、版本、入口、能力、版本策略
  scripts/          # 可执行脚本：validate/build_tasks/run_task/score 等
```

当前主要 Skill 类型：

- `skills/benchmarks/`：Benchmark Skill，例如 `locomo`、`longmemeval`、`ovtest-health`。
- `skills/agents/`：Agent Skill，例如 `openclaw`、`generic-cli`、`hermes`。
- `skills/memories/`：Memory Backend Skill，例如 `openviking`。
- `skills/smoke/`：最小链路验证 Skill，例如 `locomo-openclaw-openviking-minimal`。
- `skills/analysis/`：结果诊断和分析 Skill，例如 LoCoMo small 链路诊断、OpenViking 写入诊断。
- `skills/instrumentation/`：供 meta agent 阅读的指导型 Skill，例如 [memory-system-auto-instrumentation](memory_bench_platform/skills/instrumentation/memory-system-auto-instrumentation/SKILL.md) 及其可复制的 [meta-agent prompt](memory_bench_platform/skills/instrumentation/memory-system-auto-instrumentation/prompts/meta-agent.md)。这类 Skill 不由 Integration Skill loader 加载，也不需要 `manifest.yaml`。

Benchmark Skill 负责：

- 声明 benchmark id、版本策略、数据集输入和可用 entrypoint。
- 校验数据文件和运行前置条件。
- 将原始样本展开为平台可执行的 case/step，或声明外部 runner。
- 提供评分脚本或结果导入字段映射。
- 定义 benchmark 特有的结果维度，例如类别、问题类型、准确率字段。

Agent Skill 负责：

- 声明 Agent id、版本策略、运行命令、健康检查和输入输出协议。
- 将平台 step 输入转换为 Agent 可接受的 CLI/API 请求。
- 解析 stdout/stderr/artifact，转换成结构化 step result。
- 记录 Agent 侧日志、token usage、错误信息和调试 artifact。

Memory Skill 负责：

- 声明记忆系统的版本策略、健康检查、配置来源和运行依赖。
- 暴露写入、commit、等待完成、recall、usage 读取等能力边界。
- 采集 memory 写入/检索的诊断证据，例如 task/session 状态、search/find 命中、usage。
- 避免让 benchmark 层关心具体记忆系统的内部索引或 chunk 策略。

## 运行数据流

平台支持两类执行路径。

### 1. 平台原生 workflow

```text
Benchmark Skill
  -> build cases / steps
  -> Platform workflow executor
  -> Agent Skill run_task / Memory Skill runner
  -> Trace / Metric / JudgeResult
  -> Analyze / Report
```

适合结构相对简单、可由平台直接展开 case/step 的 benchmark。

原生记忆链路使用串行 `single_path`：

```text
memory.ingest -> poll(memory.status) -> memory.recall -> agent -> judge
```

后续 Step 可以引用同一 Case 中已完成的前序输出：

```json
{"operation": {"$ref": "steps.memory-ingest.output.operation"}}
{"question": {"$template": "Evidence: {{ steps.memory-recall.output.evidence_text }}"}}
```

`$ref` 保留原始类型；`$template` 只接受标量占位值并返回字符串。引用范围限于 `run.*`、`case.*` 和当前 Case 的前序 `steps.*`。平台在执行第一个 Case 前拒绝未来引用、跨 Case 引用、非法 Poll probe 和可重试的 `memory.ingest`。

### 2. 外部 runner 导入

```text
Benchmark Skill entrypoint
  -> external runner, for example locomo_test
  -> external_artifacts/
  -> import_external_result
  -> reports/case_results.json
  -> analysis + run_report.html
```

适合 LoCoMo + OpenClaw + OpenViking 这类已有复杂启动、鉴权、隔离 runtime、memory 诊断和结果文件的链路。此时 `memory_bench_platform` 仍是主入口和归档报告底座，`locomo_test` 是 benchmark 专用执行层，不是并行平台。

## 使用方式

完成根目录安装后，可以在任意目录直接使用 `memory-bench`：

```bash
memory-bench list-skills
```

### 校验 Skill

```bash
memory-bench validate --benchmark locomo --data-path /path/to/locomo.json
memory-bench validate --benchmark longmemeval --data-path /path/to/longmemeval.json
memory-bench validate --agent openclaw
memory-bench validate --agent generic-cli
memory-bench validate --smoke locomo-openclaw-openviking-minimal
```

### 生成运行计划

```bash
memory-bench plan-run \
  --benchmark locomo \
  --agent openclaw \
  --memory-backend openviking
```

### 运行 smoke gate

```bash
memory-bench run-smoke \
  --smoke locomo-openclaw-openviking-minimal
```

也可以在正式 benchmark 前挂 smoke gate：

```bash
memory-bench run \
  --benchmark locomo \
  --agent openclaw \
  --entrypoint locomo_test_remote \
  --smoke-gate locomo-openclaw-openviking-minimal
```

### 运行 LoCoMo + OpenClaw + OpenViking

OpenViking ingest 路径：

```bash
memory-bench run \
  --benchmark locomo \
  --agent openclaw \
  --memory-backend openviking \
  --entrypoint locomo_test_remote \
  --run-id locomo-ov-ingest-small
```

### 运行原生 OpenViking 记忆闭环

先配置服务地址、凭据和 identity。凭据只通过进程环境传给 Memory runner，不写入 runtime context：

```bash
export OPENVIKING_API_URL=http://127.0.0.1:1933
export OPENVIKING_API_KEY=<user-or-root-key>
export OPENVIKING_ACCOUNT_ID=<account-id>
export OPENVIKING_USER_ID=<user-id>
export OPENVIKING_AGENT_ID=<agent-id>
export OPENVIKING_BIN=ov

memory-bench run \
  --benchmark ovtest-memory \
  --agent generic-cli \
  --memory-backend openviking
```

该 smoke workload 写入固定事实，轮询写入完成状态，执行 Recall，再把 `evidence_text` 注入 Agent 输入。`records/traces.json` 保存每次 `poll_probe`，`records/metrics.json` 保存 Poll 和 Memory runner 指标。

OpenClaw 完整执行 LoCoMo 路径：

```bash
memory-bench run \
  --benchmark locomo \
  --agent openclaw \
  --memory-backend openviking \
  --entrypoint openclaw_import \
  --run-id locomo-openclaw-full-small
```

LoCoMo Native Workflow 默认使用 LLM Judge，不再使用字符串精确或包含匹配。运行前需要提供：

```bash
export LOCOMO_API_KEY=<judge-api-key>
export LOCOMO_BASE_URL=<openai-compatible-base-url>
export LOCOMO_METRIC_MODEL=<judge-model>
```

平台默认不为 OpenAI 兼容的 Judge 请求指定输出 Token 上限，实际限制由模型服务决定。需要固定上限时可设置 `MEMORY_BENCH_JUDGE_MAX_TOKENS`，例如 `2048`。Benchmark 显式配置的 `judging.max_tokens` 优先。Anthropic Messages 要求传入该参数，未配置时使用 `4096`。这些设置只影响评分。

LoCoMo 和 LongMemEval 的 `score-run` 补评优先使用运行归档 `records/run_contract.json` 中显式设置的 `judge_runtime.max_tokens`。没有运行契约或未记录该上限时，依次使用当前 benchmark 的 `judging.max_tokens` 和环境变量 `MEMORY_BENCH_JUDGE_MAX_TOKENS`。均未设置时由模型服务决定。

LoCoMo 和 LongMemEval 补评将 Judge 标记为截断（`finish_reason=length`）或无法解析的回复计为未评分，逐题记录原因。`overall_accuracy` 只计算已评分题目，全部未评分时为 `null`。BEAM 继续按官方规则汇总已有分数。

这三个数据集的 `score-run` 都会在评分汇总中返回已评分数 `total_scored`、未评分数 `total_ungraded` 和覆盖率 `evaluation_coverage`（已评分数除以总题数）。全部、部分和没有题目获评时，状态分别为 `ok`、`partial` 和 `invalid`。比较得分时请同时检查覆盖率。

LongMemEval 补评读取 Judge 回复开头明确的 `yes` 或 `no` 判定。无法解析的回复在逐题结果中记为 `label: null`，附带错误原因，计入 `total_ungraded`。部分未评分时状态为 `partial`，准确率只按已评分题计算。无已评分题时状态为 `invalid`，准确率为空。

Judge 配置由 Benchmark manifest 声明并进入 Run Contract。每道 QA 完成后，平台直接生成正式 `JudgeResult`，统一写入 `records/judge_results.json`、`reports/summary.json`、`reports/case_results.json` 和 HTML 报告。缺少 Judge 配置时，Case 会标记为 `judge-config-missing`，不会回退到字符串判断。

### 运行 LongMemEval

```bash
memory-bench run \
  --benchmark longmemeval \
  --agent openclaw \
  --memory-backend openviking \
  --data-path /path/to/longmemeval.json
```

### 分析已有 run

```bash
memory-bench analyze-run \
  --run-dir /path/to/run-directory
```

分析报告中的 observed_score 展示已完成评分题目的实际得分，并同时列出
evaluation_coverage、已评分和未评分数量。即使 compact 超时或召回失败导致
完整性检查不通过，已有得分也会保留在 JSON、Markdown 和 HTML 中。
准确率以已评分题目为分母；BEAM 继续使用其分类分数聚合，不换算成满分题通过率。
所有题目均未评分时显示“—”，正常零分显示 0.00%。
benchmark_score 和运行完整性标记保留原有规则，错误不会被改成成功；
这项报告调整不重跑历史、QA 或 Judge，也不改变提示词和 Token 统计。

## 结果目录和报告

每次 run 默认写入：

```text
runs/<run-id>/
  run.json
  records/
    run_contract.json
    version_selection.json
    cases.json
    steps.json
    step_results.json
    traces.json
    metrics.json
    artifacts.json
    external_entrypoint.json
  logs/
    external_runner.stdout.log
    external_runner.stderr.log
  artifacts/
    monitor/
      samples.jsonl
      summary.json
  external_artifacts/
    <entrypoint>/
  reports/
    summary.json
    case_results.json
    external_result_summary.json
    analysis.json
    analysis.md
    run_report.html
    timing_report.json
    timing_report.html
```

重点报告：

- `reports/run_report.html`：主报告，包含准确率、case 明细、资源摘要、阶段耗时卡片、CPU/内存/IO 曲线、阶段时间轴和关键诊断。
- `reports/timing_report.html`：细化耗时报告，展示 ingest、QA、recall、LLM、consistency check 等阶段的调用层级和耗时分布。
- `reports/analysis.json`：机器可读分析结果，适合后续自动汇总。
- `artifacts/monitor/`：资源采样原始数据，包含进程级 CPU、内存和 IO 采样。

## 当前已接入能力

- Benchmark：`LoCoMo`、`LongMemEval`、`OVTest health/memory/admin-memory`。
- Agent：`OpenClaw`、`Generic CLI Agent`、`Hermes`。
- Memory backend：`OpenViking`。
- Smoke：`locomo-openclaw-openviking-minimal` 最小链路验证。
- 报告：统一 summary、case results、analysis、run report、timing report。
- 监控：运行级资源采样，支持 CPU、进程级内存和 IO 指标归档与图表展示。
- 版本：Skill manifest 中声明版本策略，run 中归档默认策略、选择结果和实际观测版本。

近期验证过的 LoCoMo small 入口：

```text
runs/locomo-openclaw-full-small-20260701g-newkey/
  status: passed
  accuracy: 18/35 = 51.43%
  memories: 18
  entrypoint: openclaw_import
  report: reports/run_report.html
  timing: reports/timing_report.html
```

该结果说明 OpenClaw 完整执行 LoCoMo 的新入口已经可以接入平台闭环，并能输出 QA session、ingest timing、资源采样和 HTML 报告。准确率是否达到目标阈值仍取决于被测链路、模型服务、记忆写入/检索质量和数据口径，不应只凭 run 成功判定质量达标。

## 如何接入新的 Benchmark

1. 新建目录：

```text
skills/benchmarks/<benchmark-id>/
  SKILL.md
  manifest.yaml
  scripts/validate.py
  scripts/build_tasks.py
  scripts/score_predictions.py
```

2. 在 `manifest.yaml` 中声明：

- `id`、`name`、`version`、`description`
- 数据集输入要求
- 支持的 entrypoint
- 输出字段映射
- score/judge 入口
- `version_policy`

3. 如果 benchmark 可以直接展开 case/step，实现 `build_tasks.py`。

4. 如果 benchmark 已有独立 runner，在 manifest 中声明 external runner，并让 runner 输出平台可导入的结果文件。

5. 增加最小测试，至少覆盖：

- manifest 可加载
- validate 可执行
- sample 数据可展开
- score/import 字段完整
- run 目录能生成 `summary.json`、`case_results.json`、`run_report.html`

## 如何接入新的 Agent

1. 新建目录：

```text
skills/agents/<agent-id>/
  SKILL.md
  manifest.yaml
  scripts/healthcheck.py
  scripts/run_task.py
```

2. 在 `manifest.yaml` 中声明：

- Agent id、版本和版本策略
- CLI/API 启动方式
- 输入协议和输出协议
- 需要采集的 artifact
- healthcheck 入口

3. `run_task.py` 应将平台 step 输入转换为 Agent 请求，并输出结构化结果：

- answer / text output
- stdout / stderr
- token usage
- error detail
- artifact paths

4. 若 Agent 自带 memory backend 或复杂生命周期，相关能力应下沉到 Agent Skill 或 Memory Skill，不要写进 Benchmark Skill。

## 如何接入新的 Memory Backend

1. 新建目录：

```text
skills/memories/<memory-id>/
  SKILL.md
  manifest.yaml
  scripts/run_operation.py
```

2. 明确 memory backend 的能力边界：

- 初始化和健康检查
- ingest accepted 信号
- completed/drain 等待
- recall/search/find
- token usage 和 task/session usage 读取
- consistency check 或 reindex/flush 能力

3. 在 manifest 的 `entry.runner` 声明统一入口。Runner 从 stdin 读取：

```json
{
  "task_id": "memory-recall",
  "action": "recall",
  "inputs": {"query": "preferred language"},
  "runtime_context": {},
  "idempotency_key": "run:case:step"
}
```

Runner 向 stdout 写入 `status`、`state`、`operation`、`output`、`metrics`、`artifacts` 和 `error`。脚本必须输出单个 JSON 对象，并从环境读取凭据。错误、Artifact 和默认输出不得包含 API key 或 ingest 原文。

4. Benchmark 层只应知道 session、question、answer、evidence 等执行语义，不应依赖具体 chunk 切分或索引实现。

## 配置和版本策略

真实 benchmark 默认使用被测软件的最新官方 release tag。允许覆盖版本，但必须在 run archive 中记录。

推荐 manifest 结构：

```yaml
version_policy:
  default_selection: latest_official_release_tag
  resolution_order:
    - user_specified_official_version
    - latest_official_release_tag
    - verified_fallback_release_tag
    - historical_repro_release_tag
  allowed_overrides:
    - user_specified_official_version
    - verified_fallback_release_tag
    - historical_repro_release_tag
  disallowed_defaults:
    - dirty_worktree
    - dev_build
    - non_tag_commit
  targets:
    - name: openclaw
      scope: system_under_test
      version_source: upstream_release_tag
      upstream: https://github.com/openclaw/openclaw
    - name: openviking
      scope: memory_backend
      version_source: upstream_release_tag
      upstream: https://github.com/volcengine/OpenViking
  record_runtime_version: true
```

运行产物中应至少记录：

- Skill 声明的版本策略
- 默认或覆盖后的版本选择结果
- 实际运行时观测到的软件版本
- 如果使用非 release build，必须在结论或分析报告中显式标注

## 生产请求回放

`production-http-replay` 从一个目录流式读取一份 add JSONL 和一份 search JSONL，将完整 OpenMem 请求通过 Memory Skill 边界映射为 `ingest`、`status`、`recall`。目标 Memory Skill 必须在 manifest 中声明 `capabilities.raw_request_protocols: [openmem-v1]`，并支持这三个 action。

先校验目录和请求形状：

```bash
memory-bench validate \
  --benchmark production-http-replay \
  --data-path /path/to/add-and-search-directory
```

再使用兼容的 Memory Skill 回放：

```bash
memory-bench run \
  --benchmark production-http-replay \
  --entrypoint replay \
  --agent generic-cli \
  --memory-backend <openmem-v1-compatible-memory-skill> \
  --data-path /path/to/add-and-search-directory
```

执行顺序固定为 `add → drain → search`：全部 add 请求及其异步状态轮询结束后才开始 search。分离的 add/search 文件没有统一时间线，因此无法重建生产环境中的读写交错时序，第一版也不复刻请求间隔。

回放入口会先逐行完整预检 add/search 两个文件；任一文件存在非法 JSON 或请求结构时，在调用目标系统和创建回放产物前失败，错误只包含文件名、行号及错误类别。预检不把整个数据集加载到内存，但增加一次读取和解析；预检及回放期间请保持输入文件不变。

以下环境变量控制回放；括号内为默认值：

- `MEMORY_BENCH_REPLAY_ADD_CONCURRENCY`（`1`）和 `MEMORY_BENCH_REPLAY_SEARCH_CONCURRENCY`（`1`）
- `MEMORY_BENCH_REPLAY_ADD_RATE`（`0`）和 `MEMORY_BENCH_REPLAY_SEARCH_RATE`（`0`），`0` 表示不限速
- `MEMORY_BENCH_REPLAY_REQUEST_TIMEOUT_SECONDS`（`120`）
- `MEMORY_BENCH_REPLAY_POLL_INTERVAL_SECONDS`（`1`）和 `MEMORY_BENCH_REPLAY_DRAIN_TIMEOUT_SECONDS`（`600`）
- `MEMORY_BENCH_MODEL_MODE`（`real-model`），也接受 `replay-zero-delay`、`replay-with-delay`、`mock-fixed`
- `MEMORY_BENCH_PERF_TRACE_PATH`：可选的内部 span JSONL，用于 `request_id` 关联覆盖率

请求 ID 包含本轮 `run_id` 的哈希，幂等键沿用该请求 ID：同一轮重试保持稳定，不同轮回放相互隔离。目标系统打点需原样传递本轮请求 ID，历史轮次的 trace 不参与本轮匹配。

异步写入的 drain 截止时间从 ingest 返回 accepted/running 后开始计算，包含轮询间隔和 status 调用；每次 status 使用请求超时与剩余 drain 时间的较小值。正常的零命中 search（`count=0`、`memories=[]`、`evidence_text=""`）计为成功。

外部 runner 生成 `run_config.json`、`request_events.jsonl` 和 `production_replay_summary.json`，平台随后导入 case result、分析 JSON 和 HTML 报告。归档只保留 request ID、payload hash/大小/字段集合、状态、耗时、结果数量和关联统计，不保存 raw request、message、query、memory、凭据、私有 endpoint 或原始身份。关联不完整时结果标记为 exploratory，平台 run 状态为 partial，不生成可信的内部阶段归因结论。

Runner 在读取可选 trace 前保存客户端事件。指定 trace 文件读取失败或 JSON 损坏时，保留请求统计并降级为 exploratory；汇总的 `attribution_error` 记录 `trace_read_error` 或 `trace_parse_error`，不包含原始异常内容。报告导入仅接受 add/search 指标、数值字段和计数分布，拒绝未知字段及嵌套业务内容。

### 多用户与多实例

新增 `--workload-config workloads.yaml`：配置每个用户的 JSONL、固定目标实例和速率，支持 backend_direct 与 OpenClaw（`--agent openclaw`）、external/managed 实例，输出每用户/实例 JSON、CSV 与 HTML。详见 [多用户回放配置、隔离探针与报告说明](docs/multi-user-replay.md)。旧 `--data-path` 路径保持不变，两者互斥。

## 开发和验证

常用轻量检查：

```bash
cd /path/to/openGauss-MemoryWorkload/memory_bench_platform
memory-bench list-skills
memory-bench validate \
  --benchmark locomo \
  --data-path /path/to/locomo.json
memory-bench validate --agent openclaw
memory-bench validate --smoke locomo-openclaw-openviking-minimal
PYTHONPATH=. pytest -q
```

测试文件通过项目路径定位 Skill、工具脚本和 Fixture，不依赖特定机器上的绝对路径。
LoCoMo 数据不随测试包隐式提供，验证和正式运行时应显式传入 `--data-path`。

### QA 与 Judge 并发

原生 Workload 支持以下可选参数，默认值均为 `1`，保持串行执行：

```bash
# backend_direct：同一 checkpoint 内并发 QA，同时并发评分
python -m memory_bench_platform.cli run \
  --benchmark locomo --agent openclaw --memory-backend ogmemory \
  --memory-integration backend_direct --data-path /path/to/locomo.json \
  --qa-concurrency 4 --judge-concurrency 4 --run-id ogmem-direct-parallel

# agent_plugin：Agent 调用仍串行，回答完成后异步进入评分队列
python -m memory_bench_platform.cli run \
  --benchmark locomo --agent openclaw --memory-backend ogmemory \
  --memory-integration agent_plugin --data-path /path/to/locomo.json \
  --judge-concurrency 4 --run-id ogmem-plugin-parallel-judge
```

命令沿用各适配器的模型、后端和独立 runtime 配置；可将 `ogmemory` 换为
`openviking` 或 `mem0`。也可在 scenario 的 `execution_spec` 中设置
`qa_concurrency` / `judge_concurrency`，显式 CLI 参数优先。

- 仅具有独立 session 的标准 QA case 在同一 sample/checkpoint 内并发；每题内部仍先召回、后回答。
- 历史写入、compact 和 readiness 在样本内保持顺序；下一 checkpoint 前等待该样本的 QA 和评分结束。默认样本串行；跨样本并发见下文。
- `agent_plugin` 支持独立样本之间并发 QA：支持手工绑定的插件设置 `--sample-concurrency` 大于 1 并提供 `--sample-runtime-config` 后，`--qa-concurrency` 控制全局上限，每个 Gateway 默认同时最多一题。oGMemory HTTP 模式可用 `--qa-per-sample 4 --qa-concurrency 4` 开启同一 conversation 内的四题并发。
- Judge 队列独立且提交数量有界，某题评分失败保留原始回答并记为未评分，不丢弃其他结果。
- 完成顺序不影响最终报告排序。`records/execution_spec.json` 和 run 配置记录并发设置；
  `records/case-progress/` 在每题执行及评分结束后原子保存进度，异常中断后可用于排查，
  尚不提供自动续跑。
- 这些参数不控制外部 benchmark runner，也不会自动提高 Gateway/模型服务的并发上限。
  回答和 Judge 共用模型接口时，两队列会竞争同一额度，建议先用 `2` 或 `4`，按限流情况调整。
  比较耗时应使用运行起止时间；并发任务耗时之和不是总墙钟时间。

### oGMemory + OpenClaw 插件模式

关闭自动 `afterTurn` 写入，通过原生 `sessions.compact` 提交历史，使用 `compose` 召回；支持测试阶段控制和样本隔离。
准备方法、归档检查与运行限制见 [适配说明](memory_bench_platform/skills/memory_plugins/openclaw-ogmemory/SKILL.md)。

### Mem0 OSS HTTP

通过同步 OSS `/memories` 写入和 `/search` 检索接入，保留完整历史 session、日期和说话人。
支持官方 server 与 benchmark HTTP 参数配置，按运行/样本隔离记忆；QA 不写入。
服务配置、接口差异及标准运行命令见 [Mem0 适配说明](memory_bench_platform/skills/memories/mem0/SKILL.md)。
同时支持 OpenClaw `agent_plugin`：加载未经修改的官方 `@mem0/openclaw-mem0@1.2.1`，由原生 hook 捕获和召回，QA 关闭捕获。
该路径通过 TypeScript SDK 直连存储；专用环境、原生日志验证及空结果限制见 [OpenClaw + Mem0](memory_bench_platform/skills/memory_plugins/openclaw-mem0/SKILL.md)。

### Compose 一键部署与运行

使用 `memory-bench deploy --config deployment.yaml` 部署 YAML 中的 Agent、记忆系统和可选数据库/Mock，再执行 `memory-bench run --deployment <name>` 跑现有平台原生 workflow。`deploy` 可用 `--agent-config`、`--memory-config` 为指定实例覆盖配置文件字段；`deploy status --deployment <name>` 检查漂移，`undeploy --deployment <name>` 清理部署资源。YAML 格式、共享实例和准备阶段开关见 [部署配置说明](docs/deployment-yaml.md)。

### 阶段化 Profiling 与离线分析

`--profiling-config` 可用于 `run --deployment`、普通 `run` 和多用户真实负载。部署组合示例：

```yaml
schema: profiling/1
mode: best_effort
targets: [memory]
phases: [ingest, drain, recall]
hardware:
  stat: basic # 或 topdown_l1；关闭时须写成 'off'
```

```bash
memory-bench experiment --config deployment.yaml --profiling-config profile.yaml
# 只清理由本次 experiment 新建的部署，既有部署永不由此选项删除
memory-bench experiment --config deployment.yaml --profiling-config profile.yaml --cleanup-owned-deployment
memory-bench analyze-run --run-dir runs/<run-id>
```

`experiment` 顺序执行部署/既有部署校验、组合运行、离线分析，状态保存在 `runs/experiments/<id>/experiment.json`；每个组合仍写入自己的 `runs/<run-id>/`。其中 `phase_events.jsonl`、`target_registry.json`、`profiling/collector_status.json` 和 `reports/profiling_analysis.*` 可用于复核；原始 perf 数据仅在本地私有目录。`analyze-run` 不连接目标系统，可用原归档重新计算。缺少可验证阶段边界的 runner 会明确记为 `phase_boundary_unavailable`，不会把整轮耗时伪装成单个阶段。

受控重复实验与团队基线的完整用法见[性能优化飞轮第一阶段指南](docs/optimization-flywheel-phase1.md)：先固定状态准备、模型及指标策略，再按 E0 参考 → E1 发现 → E2 全新候选确认 → 人工晋升运行。`--repeat 3 --compare-baseline` 只做重复和比较，不自动确认或晋升；缺少完整质量、可靠性或必需指标证据时不能认定优化成功。comparison 归档可脱离原 run 和当前注册表离线复算。

硬件采集需要 Linux、`perf`、相应 PMU/容器 cgroup 权限；`best_effort` 在 macOS 或权限不足时保留客户端阶段指标并标记硬件 `skipped`，`required` 会在正式请求前拒绝。工具不会执行 `sudo` 或修改内核权限。`--pressure-test` 仍需独立的多 Agent 压测实现，目前不能与 `experiment` 使用。

## 记忆准备与召回失败后的 QA

原生 `backend_direct` 的标准“记忆准备 → recall → answer”流程默认继续评测，不依赖某个记忆系统的错误码判断是否允许回答：

- `ingest`、`flush` 或就绪检查失败后保留错误，继续尝试后续独立历史写入和 QA。依赖失败写入返回值的 flush 不会执行，历史准备仍标为不完整。
- QA 仍尝试召回；召回在既有重试结束后失败时，仅向回答步骤提供空 `evidence_text`，继续生成答案和评分。成功但没有记忆的召回也正常回答。
- 原始失败状态、后端返回内容、异常文件和耗时照常保存；回答步骤的 `structured_output.qa_degradation` 记录准备或召回失败原因，不将失败响应当作记忆传给模型。
- `reports/summary.json` 的 `qa_paths` 分别统计正常、降级、准备失败、召回失败、空召回的题数及评分。原因分类可能重叠；空召回不自动算失败。`degraded_qa` 保留降级题评分汇总。

继续 QA 不等于确认记忆已抽取完成。`raw_benchmark_score` 保留实际答题评分；既有完整性校验仍会根据准备完成率、运行失败率等判定 run validity，未通过时正式 `benchmark_score` 仍为空。比较结果时应同时查看降级比例，避免将无记忆回答视为记忆系统正常表现。

该行为适用于各记忆后端共用的标准直接召回流程，不修改后端适配器。配置/输入引用错误、任意工作流依赖、Agent 插件校验与隔离前置条件仍按原规则处理；回答或 Judge 自身失败仍如实记录。

## Hindsight 自部署接入

支持 Hindsight `backend_direct`：原生异步 retain、后台任务就绪检查、recall，以及既有准确率和 Token 报告。配置与命令见 [Hindsight 接入说明](docs/hindsight-backend-direct.md)。

Hindsight 官方 OpenClaw 插件的 `agent_plugin` 模式及独立运行要求见 [插件接入说明](docs/hindsight-agent-plugin.md)。

JiuwenMemory `backend_direct` 使用原生同步抽取和召回，配置与命令见 [JiuwenMemory 接入说明](docs/jiuwenmemory-backend-direct.md)。

OpenClaw + JiuwenMemory 通过统一 `cli run --memory-integration agent_plugin` 使用 v0.2.1 官方 MCP 和 Agent 主动检索，见 [MCP 接入说明](docs/jiuwenmemory-mcp.md)。

### 跨样本并发

原生测试可使用 `--sample-concurrency 2`，默认 1。六种 OpenClaw 插件组合均可在 LoCoMo 或 LongMemEval 的部署 YAML 中设置 `execution.sample_concurrency`。各系统的存储和身份隔离方式见[跨样本并发](docs/sample-concurrency.md)。
样本内继续顺序写入并等待就绪，QA/Judge 并发是全局上限。
配置、隔离要求及 Token/性能统计边界见 [跨样本并发说明](docs/sample-concurrency.md)。
