# 性能优化飞轮第一阶段操作与验收

第一阶段将原生运行归档连接到指标快照、受控比较和人工基线晋升。不会自动调参、启动确认实验或晋升基线。本指南的 E0/E1/E2 分别是参考、发现和新候选确认三批运行；测试中的固定耗时只验证功能，不能作为真实优化收益。

## 1. 准备可比较的实验

在已有、可成功运行的 [部署 YAML](deployment-yaml.md) 上补充以下配置片段。它不是完整部署文件；Agent、记忆系统、数据路径和模型配置沿用已验证的模板。

```yaml
hardware_profile: arm-server-a
experiment:
  fresh: true
  cleanup_owned_deployment: true
  repeat: 3
  state_policy: reset_each_run
  optimization_target: [memory]
  comparison_policy:
    quality_margin: 0.01
    alpha: 0.05
    min_coverage: 0.95
    min_effect: 0.05
    guardrail_margin: 0.05
    min_request_success: 0.99
    max_success_drop: 0.01
    max_system_failure_rate: 0.0
    min_runs: 3
    bootstrap_iterations: 2000
    required_metrics: ["step:memory:ingest.p95_ms", "step:memory:recall.p95_ms"]
    primary_metrics: ["step:memory:recall.p95_ms"]
```

只列实际存在且有完整证据的指标。纯召回负载可仅声明 `step:memory:recall.p95_ms`；有 profiling 时可使用 `recall.p95_ms` 等键，但不能把 profiling 与 step_timing 混比。`primary_metrics` 必须是非空的 required 子集。先通过原生报告核实计时语义，再在 E0 之前固定策略；测量后删指标或放宽阈值不能用于常规晋升。

每组合每轮均须声明真实准备命令，可放在组合的 `preparation` 或共享记忆实例中：

```yaml
shared_memory_instances:
  memory-common:
    memory: your-memory
    preparation:
      reset_before_run:
        enabled: true
        target: memory
        command: [python3, /app/reset_logical_seed.py]
      state_probe:
        enabled: true
        target: memory
        command: [python3, /app/probe_logical_seed.py]
```

这些脚本由被测系统提供，必须实际重置或核验本次实验自己的数据，并输出 `{"ok": true, "state_digest": "<64位小写SHA-256>"}`。不要只打印固定成功值。digest 表示逻辑 seed 身份，不应包含随索引布局、缓存或正常写入变化的物理状态。执行次序为 reset → probe → warmup → 启动前 probe → workload → post-probe；准备从 attempted 开始计数，reset/probe 失败记为 system_failure。

`read_only_seeded` 可用于已有 seed 和明确只读的 workflow，需要前后 probe 相同；Agent、插件、bash 或写操作不能据此冒充只读。旧 YAML 的 `carry_over` 仍可探索，但不允许晋升。`fresh` 要求同名部署不存在，平台不会隐式删除；cleanup 仅删除当前实验新建且身份一致的部署，已有部署始终保留。

模型控制必须指向已经渲染的配置，不能手工写 `verified`。例如 Agent 的 runtime 配置具有 `llm.provider/model/revision` 和实际参数：

```yaml
experiment:
  model_controls:
    agent_llm:
      service: agent
      config: runtime
      provider_class: /llm/provider
      model_id: /llm/model
      revision: /llm/revision
      settings: /llm
```

将该字段合入上面的同一个 `experiment` 映射，不要重复 YAML 键。记忆侧 LLM、Embedding 等实际模型角色也按相同方式声明，service/config/JSON pointer 应与部署文件一致。缺有效模型标识、revision、settings 或评分证据时保留 unverified/unknown，只允许探索；声明不代替对真实运行解析结果的核对。Judge、评分题集/模板、模型设置、CPU/内存/NUMA、并发、retry/timeout、预热、测量来源与代理配置均属于固定条件。

## 2. E0：至少三轮并初始化参考

以下命令始终在同一个工作目录运行，`e0.yaml`、`e1.yaml` 使用同一负载与固定协议，只允许改变已声明的 memory 优化目标。将输出目录替换到后续命令，平台不会自动串联下一阶段。

```bash
export MEMORY_BENCH_BASELINE_DIR="$PWD/baselines"
memory-bench experiment --config e0.yaml --repeat 3
```

记录输出的 `runs/experiments/<E0>`。检查 experiment.json 的三条 attempt/组合及所有 suite_dirs：准备成功、完整结束、零 system/unknown failure，评分 coverage=1.0、同一题集、同一 variant，必需指标有样本与成功率。`suite_dir` 为兼容旧工具仍指第一轮，不能只用它代表整个重复实验。

```bash
memory-bench baseline promote --experiment runs/experiments/<E0> \
  --force --reason "初始化固定协议参考"
memory-bench baseline list
```

`--force` 只用于初始化或显式重置，仍要求至少三次完整受控 run、冻结上下文、硬件事实、完整质量/正确性、预声明策略和必需指标，不绕过系统/未知失败。初始化不声称优化成功。策略变更要显式重置并记录 reason；历史条目保留当时的 policy 及哈希。

## 3. E1：发现候选改进

只修改允许的记忆配置或镜像，保持模型、资源、题集、状态协议和策略不变。硬件标签相同但自动采集的 facts 不符仍为不可比。协议变化会改变 workload/key；使用注册表时可能表现为 `no_baseline`，不能把找到新 key 当成沿用原基线。可显式对照两批归档诊断固定条件漂移。

```bash
memory-bench experiment --config e1.yaml --repeat 3 --compare-baseline
# 或对已有完整实验显式比较：
memory-bench compare --candidate runs/experiments/<E1> --against-baseline
```

检查 experiment.json 的 comparison.directory 和该目录下的 compare.json、findings.json、compare_report.html。比较失败或 no_baseline 与 workload 状态独立记录；不能只看到 experiment completed 就认定 improved。所有组合都通过才有 total improved；普通比较完成默认退出 0，包括未决/回退，自动化消费者必须读取 verdict。`--fail-on regressed,quality_regression,mixed` 可对这些结论返回 3，但不会替代晋升检查。

质量使用每个完整 run 的实际主指标，固定题集全评分且每侧至少三轮。单侧下界严格大于 `-quality_margin` 才通过，上界严格小于该值为回退，等于边界或证据不足为未决。0.01 是绝对 1 个百分点。McNemar 仅诊断：100 题新增四错时 p=0.0625 也不能判定质量通过；九题各升 .01、一题降 .5 同样可能整体回退。BEAM 按 sample → category → overall 的真实权重聚合。

性能使用双侧 95% bootstrap CI，所有 required guardrail 须通过，至少一个 primary 的 p95 相对差 CI 上界严格小于 `-min_effect` 才可宣称提升。缺 recall 不能靠更快的 ingest 或取指标交集消除；九次系统失败、一次成功的 attempted 分母为 10。unknown failure、未完成计划或缺少状态证据不能当作零失败。三轮只是最低重复要求，`replicated` 不等于统计显著或真实质量永不下降。

只有 E1 对应组合 improved 才进入常规确认。若未通过，保留实际质量、可靠性和必需指标结论，停止常规晋升，不删失败轮次或事后改策略。

## 4. E2：单独启动全新候选确认，再人工晋升

```bash
memory-bench experiment --config e1.yaml --repeat 3 --compare-baseline \
  --confirm-of runs/comparisons/<E1-compare>
memory-bench baseline promote --compare runs/comparisons/<E2-compare> \
  --combination <组合ID> --reason "固定题集和条件下的新候选重复确认"
```

E2 在 E1 comparison 完成后另行启动，使用至少三个新 run ID，保持 E1 的候选 variant、baseline inputs、policy 和协议；不得拿 E1 候选重复比较来充当确认。E1 和 E2 对应组合都须 improved，只有 E2 候选进入 current.snapshots。普通 discovery 无论多快都不能直接晋升；E2 的质量回退或策略漂移也不能被已通过的 E1 掩盖。

确认复用冻结基线，因此是“新候选重复确认”，不是两侧均重新采样的独立 A/B。共享基线的噪声、宿主资源竞争与跨机漂移仍是限制。基线在当前 clone 的每 key 锁内复核 SHA 后原子写入；发现被他人修改应重新比较，不能强行覆盖。该锁不提供跨 clone 或跨机器事务保证。

## 5. 共享、隐私与离线复算

共享 `baselines/<key>.json` 和完整 comparison 目录；团队 baseline 根据共享范围单独提交，原始 `runs/` 不提交。comparison 的 inputs 包含快照、attempt 清单、findings 证据和原 registry 文件；confirmation 还包含 manifest 指定的 discovery 副本。必须保留完整目录结构和文件，不能仅复制 compare.json。

```python
from pathlib import Path
from memory_bench_platform.flywheel.compare import recompute_comparison

result = recompute_comparison(Path("copied-comparison"))
print(result["role"], result["total_verdict"])
```

复制到另一目录、切换工作目录，甚至原始 run、部署状态和当前 registry 已不可用时，重算只依赖 inputs。更新注册表或 history 裁剪样本不影响旧比较；修改快照、manifest 或结果会被哈希/一致性校验拒绝。校验不能代替对恶意整体改写的外部真实性认证。

五类 Schema 分别约束部署上下文、指标快照、compare、findings 和 baseline。自动提取字段只保留匿名键、哈希、数值、有限枚举及归档内相对路径，不复制问题/答案/记忆、凭据、URL、邮箱或主机身份。另有两项由操作者负责：`--reason` 按填写内容保存，`promoted_by` 来自 git user.name，格式检查不等于敏感内容检测；必须确认两者可公开，不填业务文本、URL 或凭据。历史记录及其 registry 副本也会一起共享，需检查其原有 reason 和署名。原生 run_report.html 的既有 QA 内容和私有日志不属于可公开共享的数据；只有新增结论区及 comparison 报告受这里的脱敏契约约束。

## 6. 自动化验收与真实验收状态

从平台子目录运行：

```bash
python3 -m pytest tests/test_flywheel_e2e.py -q
python3 -m pytest tests -q
```

新增集成测试使用合成模型/评分及确定耗时，验证 E0 → E1 → E2 → promote、拒绝反例、五类 Schema、匿名化和搬迁后离线复算；既有部署集成另验证真实 Docker reset/probe。它们均不证明真实模型延迟得到优化。

真实验收需额外指定已核实的原生部署/数据/模型和允许的候选改动：记录机器 A 的 E0、E1 及全部 gates；仅当 E1 improved 才启动 E2 和尝试普通晋升。无真实 improved 或外部依赖不完整时，如实记录未通过/待验收。同规格机器 B 仍须核对 facts、协议与重复波动，不能用 macOS/ARM 的 fixture 一致替代真实跨机验收。当前实现交付的自动化状态和明确未完成的真实验收，见[开发计划的 Task10 记录](superpowers/plans/2026-12-01-optimization-flywheel-phase1.md)。

## Phase 1.5 参考部署

[受控配置](../examples/ogmemory-openclaw/deployment-direct-flywheel.yaml) 只用于专属 Docker 环境。每轮新建 openGauss、oGMemory 和 OpenClaw，使用容器可写层，关闭 warmup，结束时核对归属并清理。原示例不变。硬件标签须与实机相符。

在示例目录准备权限为 0600 的私有 `.env`，沿用 direct 部署的镜像、端口、数据库和网关凭据。设置 LLM_BASE_URL、LLM_API_KEY、LLM_MODEL 和 LOCOMO_BASE_URL、LOCOMO_API_KEY、LOCOMO_METRIC_MODEL。Judge 上限用 MEMORY_BENCH_JUDGE_MAX_TOKENS 冻结。OGMEM_RUNTIME_VERSION 记录实际镜像版本，OGMEM_COMPOSE_TOKEN_BUDGET 首轮为 128000。向量服务使用隔离网络可达的 EMBEDDING_BASE_URL（以 /v1 结尾）、EMBEDDING_MODEL、EMBEDDING_DIMENSION 和 EMBEDDING_API_KEY。将 EMBEDDING_CONTAINER 设为实际 TEI 容器名。平台核对端口和健康状态，通过容器内 PID 1 的 text-embeddings-router 文件映射确认权重来源。若映射 model.safetensors，使用该文件 SHA-256。若映射 onnx/model.onnx_data，使用参考镜像 onnx 目录中按路径排序的文件摘要清单计算 revision，覆盖计算图、外部张量和常量。只有 pytorch_model.bin 文件或 MODEL_INFO.txt 声明无法确认加载来源。无法核实的布局不通过受控检查。

跨轮模型设置摘要包含 TEI `/info` 返回的批处理、并发、截断和分词线程设置，以及默认提示词或提示词名称的 SHA-256。提示词原文不会写入运行证据。容器 ID 和启动时间只用于本轮前后核对。使用新版参考配置重新采样后再比较，旧归档保留原指纹。

每个组合的 suite_summary.json 在 tei_runtime 中保存运行前后权重与配置摘要、镜像 ID、资源限额和实例信息。前后身份不同会标记为 embedding_runtime_changed。文件或目录的 ctime 必须早于容器启动时间，两者按纳秒比较。运行后无法核实模型文件时，tei_runtime.after.error 记录 unverified_embedding_weights。多轮重建实例时，平台在每次卸载前核对归属，将服务日志写入实验目录下的 round-1、round-2 等私有目录。单轮日志仍在实验目录根部。

本次先使用现有 locomo_small.json，SHA-256 为 `85ef7d7bbf41c0a40105030d1ef075ccd64d14c295daba1ff73e3d3a573141d8`。该文件包含 conv-26 的 4 段历史、50 题，过滤第 5 类后计分 35 题。将 DATA_PATH 指向该文件绝对路径，在项目根目录执行以下命令。

```bash
memory-bench experiment --config examples/ogmemory-openclaw/deployment-direct-flywheel.yaml --repeat 1
```

正式双会话参考集可从以下固定源生成。前两个完整会话为 conv-26 和 conv-30，后八个保留用于独立验证，禁止按题拆分。小样本与本集合的工作负载键不同，不能混合。原始数据和保留集不入库。

```bash
python3 - /path/to/locomo10.json /path/to/locomo-two.json <<'PY'
import hashlib, json, pathlib, sys
source = pathlib.Path(sys.argv[1]).read_bytes()
sha = lambda data: hashlib.sha256(data).hexdigest()
assert sha(source) == "5da1af63b66d5bba1c00e40eecff7a825ba202927f5c1e563670f89d0dfbfad4"
rows = json.loads(source)
ids = [s["sample_id"] for s in rows]
assert len(set(ids)) == len(ids) == 10
split = json.dumps([ids[:2], ids[2:]], separators=(",", ":")).encode()
assert sha(split) == "2452829160cc59ef2ec413440d2f1e92c12729de1a069259e368a97f537fd1ed"
data = json.dumps(rows[:2], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
assert sha(data) == "5e59c8795a6344c1f629b70fe8a5e0292e318bb1135e0ec848476b50781ec7c0"
assert sum(str(q.get("category")) != "5" for row in rows[:2] for q in row["qa"]) == 233
with pathlib.Path(sys.argv[2]).open("xb") as out:
    out.write(data)
PY
```
