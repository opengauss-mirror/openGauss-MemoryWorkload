# Compose 部署配置

可直接取得的模板和完整操作步骤见 [一键实验示例](../examples/deploy-and-test.md)。
复用现有部署 YAML 即可执行 `memory-bench experiment --config deployment.yaml`；
`--profiling-config` 现在可选，未指定时不启动性能采集。

```yaml
schema: deployment/1
env_file: .env                 # 相对于 YAML 目录，显式加载；Shell 环境优先
local_images_only: true        # 本地缺镜像时启动前失败，不自动拉取
experiment:
  fresh: true                 # 拒绝复用已有部署，不隐式删除
  cleanup_owned_deployment: true  # 成功/失败均清理本命令创建的部署，保留报告
```

## 逐轮状态准备与协议归档

`run --deployment` 和 `experiment` 会在每个原生子运行的 `records/deployment_context.json` 中先归档 planned 上下文。原生 CLI 解析实际 Cases、Steps、评分配置和并发后，在执行前原子冻结为 frozen；之后的分析不会改写它。完成后的状态证据写入 `run.json.environment.experiment_evidence`、suite 摘要和分析 JSON。父进程尚未完成检查时，分析中的 `state_verified` 为 null。

旧 YAML 默认 `experiment.state_policy: carry_over`，可继续探索，但不作为状态已验证的受控实验。需要逐轮重置时，在组合或共享记忆实例的 `preparation` 中声明命令：

```yaml
hardware_profile: arm-server-a
experiment:
  state_policy: reset_each_run
  optimization_target: [memory]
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

两个命令都必须成功退出并输出 `{"ok": true, "state_digest": "<64位小写SHA-256>"}`；reset 的 digest 必须与随后 probe 一致。digest 表示逻辑 seed 身份，不能使用随写入变化的索引或缓存目录摘要。平台依次执行 reset、probe、原有 warmup、运行前 probe、workflow、post-probe；运行前 probe 必须证明 warmup 未改变逻辑 seed，否则以 pre_run_state_changed 拒绝启动子运行。通过后才发布待冻结的初始状态摘要。归档中只保留白名单摘要，不保存命令输出。`read_only_seeded` 跳过 reset，要求 workflow 只含显式只读 memory 操作或 wait，且前后 digest 相同；Agent、bash、插件及写操作不能证明只读，会在执行前拒绝。准备、probe 或状态校验失败记为 system_failure；部署时原有 seed/readiness 生命周期不变。组合声明了一组逐轮命令时使用该组，否则继承共享实例的命令；共享命令的 mock 目标始终是共享 Mock。

`model_mode` 根据实际 Mock 拓扑确定：存在组合或共享 Mock 时为 `mock-fixed`，否则为 `real-model`。可选的 `experiment.model_mode` 只用于核对声明；当前部署入口不能通过它启用 replay。实际 trace 模式与归档声明不一致时拒绝冻结。

`experiment.comparison_policy` 使用飞轮 policy 契约，包含完整门槛及 required_metrics/primary_metrics。也可在 experiment 同级声明这两个指标列表，平台合入 policy；重复声明有冲突时拒绝加载。policy 归档在 `records/declared_policy.json`，其哈希进入上下文。

固定模型信息可通过 `experiment.model_controls` 指向已经渲染部署的配置，不接受直接填写的 verified 结论。例如配置 `runtime.json` 的字段为 `llm.provider/model/revision`：

```yaml
experiment:
  model_controls:
    llm:
      service: agent
      config: runtime
      provider_class: /llm/provider
      model_id: /llm/model
      revision: /llm/revision
      settings: /llm
```

模型标识只接受安全的逻辑名称和已知语义字段；缺少配置、非空 settings 或 revision 时保持 unverified。service 可为 agent/memory，config 为渲染配置的逻辑名称（无扩展名），支持 `memos/config`。OpenClaw 的生成 token 不进入固定配置摘要，所选 memory 插件配置及其渲染的 memory 配置单独记在 memory 键下；模型控制摘要仍属于固定协议。硬件缺值保留 null；配置、模型 settings、数据集和评分内容仅保存哈希，不复制凭据、endpoint 或主机身份。当前组合使用的模型代理镜像及其有效 PROXY_CONFIG 的规范化 JSON 摘要也进入归档，并始终作为固定采集条件；切换代理镜像或 LLM/Embedding 上游会改变固定协议摘要。代理配置仅保存摘要，不保存上游地址原文。OpenClaw 的实际 HTTP/CLI 传输方式复用运行器解析规则，包含 trace 注入及样本/Gateway 环境覆盖，同样进入固定摘要；不归档端点地址或环境原文。

原生 benchmark 通过受限聚合契约提取质量，未知或缺失证据仍保持 unknown/unverified。归档完成不代表已满足晋升条件，也不代表完成真实性能测量。重复实验、预声明必需指标、E0 初始化 → E1 discovery → E2 新候选确认 → 人工晋升，以及离线复算的完整操作见[性能优化飞轮第一阶段指南](optimization-flywheel-phase1.md)。

## 配置 QA 和 Judge 并发

在 `deployment.yaml` 中找到要运行的 `combinations` 条目，在 `memory_integration` 同级添加 `execution`。例如：

```yaml
    memory_integration: backend_direct
    execution:
      sample_concurrency: 2
      qa_concurrency: 4
      judge_concurrency: 4
```

`experiment --config deployment.yaml` 和 `run --deployment <部署名>` 都会读取对应组合的配置。使用 Workload 原生入口时，这两个值须为正整数，省略时各为 `1`。

- `backend_direct` 将样本、QA 和 Judge 并发上限分别传给原生 `cli run`。上例最多并行处理两个样本，共用全局 QA、Judge 并发预算。每个样本沿用原生运行器的历史写入顺序、就绪检查和记忆隔离规则。增加样本并发无需增加 Gateway。采集阶段性能（profiling）时使用 `sample_concurrency: 1`。
- LoCoMo 和 LongMemEval 的 OpenClaw 组合支持 `execution.sample_concurrency`。每个活跃样本独占一个 Gateway。oGMemory、Hindsight、OpenViking、JiuwenMemory 共享记忆服务，Mem0 OSS 共享 PGVector，MemOS Local 按 Gateway 隔离本地数据库。详见[跨样本并发](sample-concurrency.md)。
- `agent_plugin` 支持单独配置 Judge 并发。样本并发为 1 时，QA 并发须为 1 或省略；启用多 Gateway 时可配置跨样本 QA 并发，每个样本同时回答一题，全局 QA 上限取配置值和实际 Gateway 数量的较小值。

## 环境变量和服务配置

声明 `env_file` 后，部署 YAML 的值支持 `${NAME}`、`${NAME:-default}`；
完整标量 `${NAME:int}`、`${NAME:float}`、`${NAME:bool}` 保留对应类型，
`$${NAME}` 表示字面量 `${NAME}`。替换发生在解析后，不执行 Shell。
`config_files` 和 `plugin_runtime` 可显式设置 `expand_env: true`，为源 JSON/YAML
生成运行副本，源文件不变；这时 `config_files.parameters` 可以省略。
对含密钥的配置保持默认 `0600`；`0644` 仅用于仍保留占位符、不含密钥的模板。
`.env`、模板和有效环境输入变化会导致状态检查失败，需要重建。

清理前自动归档每个自有容器最近 10000 行日志，目录 0700、日志 0600。
已有部署不归当前实验所有，永远不会被该实验自动清理。
`Service.privileged` 默认 false，仅在目标镜像官方部署确实要求时显式启用。

`memory-bench deploy` 从一份 YAML 创建本机 Docker Compose 测试环境。需要 Docker Compose v2、可用的镜像、已存在的 Agent/Memory/Benchmark Skill 和实际测试数据。服务镜像需提供健康检查所需的程序，以及返回结构化 JSON 的只读 `verify.command`。部署命令本身不构造被测系统的配置文件；它从提供的 JSON/YAML 配置源文件生成各实例的副本。

```bash
memory-bench deploy --config deployment.yaml \
  --agent-config 'claw-mem0:log_level="debug"' \
  --memory-config 'claw-mem0:workers=4'
memory-bench deploy status --deployment locomo-matrix
memory-bench run --deployment locomo-matrix
memory-bench run --deployment locomo-matrix --combination claw-mem0
memory-bench undeploy --deployment locomo-matrix
```

`--agent-config` 与 `--memory-config` 可重复。格式是 `<实例 ID>:<参数名>=<JSON 值>`。Agent 实例 ID 是组合 ID；独立记忆实例 ID 也是组合 ID；共享记忆实例 ID 是 `shared_memory_instances` 的键。值按 JSON 解析，因此字符串要包含双引号，数字和布尔值保持原类型。配置中未列出的字段不能从 CLI 修改；重复参数、未知实例或类型不匹配会在启动容器前报错。CLI 参数只用于非敏感设置，凭据应经 `environment_from` 传入。

最小结构示例（镜像、配置路径和 verify 命令是示意，须替换为实际可用值）：

```yaml
schema: deployment/1
name: locomo-matrix
agents:
  claw:
    skill: openclaw
    image: {name: example/openclaw:tag, archive: ./images/openclaw.tar}
    container_port: 18789
    healthcheck: [CMD, node, /app/healthcheck.js]
    service_endpoints: {MEMORY_URL: memory}
    config_files:
      runtime:
        source: ./configs/openclaw.json
        target: /runtime/openclaw.json
        format: json
        parameters:
          log_level: {pointer: /logging/level, type: string}
    verify: {command: [node, /app/verify-runtime.js], expected_version: v1}
    client: {endpoint_env: OPENCLAW_GATEWAY_URL}
memories:
  mem0:
    skill: mem0
    image: {name: example/mem0:tag}
    container_port: 8000
    healthcheck: [CMD, python, /app/healthcheck.py]
    config_files:
      runtime:
        source: ./configs/mem0.yaml
        target: /app/config.yaml
        format: yaml
        parameters:
          workers: {pointer: /server/workers, type: integer}
    state_mounts: [{target: /app/data}]
    verify: {command: [python, /app/verify_runtime.py], expected_version: v1}
    client: {endpoint_env: MEM0_API_URL}
combinations:
  - id: claw-mem0
    benchmark: locomo
    agent: claw
    memory: mem0
    memory_integration: agent_plugin
    data_path: ./data/locomo_small.json
```

### 宿主机 Agent

`deployment/1` 支持在宿主机运行进程型 Agent。以 DeepSeek Harness 为例，Agent 模板只允许以下两个字段。

```yaml
agents:
  harness:
    skill: deepseek-harness
    placement: host
```

Agent Skill 须声明 `runtime.mode: process`。请在运行 Workload 的 Python 环境安装 SDK 并提供答题模型配置。Compose 不创建 Agent 容器，因而无需填写镜像、`client`、健康检查或 `verify`。记忆服务使用 `placement: service`，Workload 通过其 `client.endpoint_env` 注入映射到宿主机的服务地址。

- 不支持 Gateway Pool、Agent 容器副本、托管的 `plugin_runtime`、针对 Agent 容器的模型控制或容器核验步骤。
- `agent_plugin` 要求插件声明 `uses_deployed_memory: true`，当前仅支持串行样本。Harness 的 oGMemory 插件由宿主进程加载。
- 参见 [Harness 一键部署示例](../examples/deploy-and-test.md#deepseek-harness)。

### 服务环境变量指纹

容器服务可用 `fingerprint_env` 列出影响实验结果的非敏感参数，例如 `fingerprint_env: [WORKER_THREADS]`。每个名称必须在本服务的 `environment` 中显式定义，且不能被 `environment_from` 或 `service_endpoints` 覆盖。平台将这些参数展开后的键值摘要纳入实验配置指纹。不要列入密钥或凭据。

### OpenClaw Gateway Pool

一个组合需要多个 OpenClaw Gateway 时，可在同一部署中启用 Gateway Pool。以下字段是在上方 YAML 示例中的增量配置；Pool 镜像必须包含与参考项目 `gateway_pool.py` 的 `--host`、`--port`、`--upstream`、`--expected` 参数兼容的程序，健康检查需验证 `/pool/status`。上方 `agents.claw.client.endpoint_env` 应设为 `OPENCLAW_GATEWAY_URL`。

```yaml
gateway_pools:
  claw-pool:
    kind: openclaw_http_pool_v1
    image: {name: example/runner-with-gateway-pool:tag, archive: ./images/runner.tar}
    command: [python, /workspace/scripts/gateway_pool.py]
    container_port: 29789
    healthcheck: [CMD, python, /workspace/scripts/check_pool.py]
    resources: {cpus: 1, memory_mb: 256}
combinations:
  - id: claw-mem0
    benchmark: locomo
    agent: claw
    agent_replicas: 3
    gateway_pool: claw-pool
    memory: mem0
    memory_integration: agent_plugin
    data_path: ./data/locomo_small.json
```

`deploy` 给三个 Gateway 分别生成配置副本和 state 卷，并在其健康后启动 Pool；`run --deployment ... --combination claw-mem0` 访问 Pool 的宿主回环端口。`--agent-config 'claw-mem0:log_level="debug"'` 对三个副本应用相同的允许字段覆盖。每个组合拥有独立 Pool；即使多个组合共用记忆实例，也不会共用 Pool 的用户分配表。部署和运行会核对 Pool 上游、容器重启及配置漂移；报告只保留脱敏的用户分配和各上游请求量。未配置 `gateway_pool` 的组合仍使用一个 Agent 容器。启用 Pool 的组合不能使用指向 Agent 容器的 `preparation.seed` 或 `preparation.warmup` 命令，因为容器内命令不会经过 Pool。当前 `pressure_tests` 仍由部署命令拒绝，多用户压测需要单独实现。

### OpenClaw IPv4 提供方域名

若 OpenClaw 容器所在网络只能访问 IPv4，而模型提供方域名同时返回 A 和 AAAA 记录，可在对应 Agent 模板中显式设置域名列表：

```yaml
agents:
  claw:
    environment:
      MEMORY_BENCH_IPV4_ONLY_HOSTS: codex.example.com,embedding.example.com
```

设置后，`deploy` 将仓库中的 `skills/agents/openclaw/scripts/ipv4_provider_dns.cjs` 只读挂载到每个 OpenClaw 容器的 `/opt/memory-bench/ipv4_provider_dns.cjs`，并在已有 `NODE_OPTIONS` 后追加 `--require=/opt/memory-bench/ipv4_provider_dns.cjs`。Node 启动时会预加载脚本，仅对列表中的域名强制 IPv4 查询；未配置时不会挂载或预加载。部署后可检查生成的 Compose 配置中该容器的 `environment.NODE_OPTIONS` 和 `volumes`，并在容器内运行 `node -e 'require("node:dns").lookup("codex.example.com", {all:true}, (error, addresses) => { if (error) throw error; console.log(addresses) })'` 验证返回的地址族。域名应替换为实际提供方域名，且该域名需要有可用的 A 记录。

`image.archive` 可省略；指定时先执行 `docker load`，再检查镜像名。当前不校验 archive SHA256 或架构。相对路径以部署 YAML 所在目录为基准。`config_files` 只支持 JSON/YAML、已有字段的 RFC 6901 路径，以及 `string`、`integer`、`number`、`boolean` 四种标量类型。每个物理实例的配置副本只读挂载到容器，原文件不变。生成目录默认位于当前工作目录的 `.memory-bench/deployments/<name>/`，清理部署时删除。

默认配置副本权限为 `0600`。以非 root 用户运行的容器可在对应 `config_files` 项中设置 `mode: '0644'`；生成目录仍为 `0700`，副本只读挂载，但容器内其他用户也能读取该文件。仅在文件不含明文凭据时使用。

Docker 默认地址池耗尽时，可用 `network_subnets` 给每个组合组的网络指定未占用的 IPv4 网段。例如 `network_subnets: {claw-mem0: {storage_net: 10.253.246.0/28, agent_net_claw_mem0: 10.253.247.0/28}}`。组键为组合 ID（共享记忆时为共享实例 ID），Agent 网络名由组合 ID 中的 `-` 转为 `_`。未指定的网络仍由 Docker 自动分配；配置校验会拒绝未知网络、无效网段、配置内重叠网段，以及扣除网络地址、广播地址和网关地址后不足以容纳实际服务数的网段。

可选的 `vectors`、`graphs`、`mocks` 与组合中的 `vector`、`graph`、`mock` 引用按需要创建。数据库模板使用与服务相同的 `image`、`container_port`、`healthcheck`、`state_mounts` 和 `resources` 字段。Mock 模板使用 `endpoints` 声明命名端口，例如 `chat`、`embedding`；被组合或共享记忆实例选中的 Mock 会启动，顶层未被选中的 Mock 模板不会启动。服务通过 `service_endpoints` 的 `mock.chat` 等名字接入其端点。记忆系统引用向量库或图数据库时，必须声明对应 `service_endpoints`。Agent 插件模式须声明 `memory` 引用。宿主端口只绑定 127.0.0.1，部署后查询实际端口。

默认每个组合有独立 Agent、记忆实例和数据卷。若几个组合引用同一个 `shared_memory_instances` 键，它们共用一套记忆实例、数据库和数据卷；Agent 仍各自独立。共享实例的 CLI 配置覆盖只接受该共享实例 ID。`run --deployment` 默认依 YAML 顺序执行全部组合；`--combination` 只执行指定组合。共享实例的后续组合可看到前一组写入的数据，报告保留运行顺序和物理实例 ID。

`preparation.seed.enabled` 和 `preparation.warmup.enabled` 默认为 `false`。启用基线 seed 时必须同时启用 `preparation.readiness`；基线 seed 与索引就绪在 deploy 执行，warmup 在每次 run 的正式 workflow 前执行。共享记忆实例的基线准备配置放在该实例下，只执行一次。压测用户身份相关的 seed 仍属于 run 准备阶段。当前 CLI 会显式拒绝 `pressure_tests`；多 Agent、多用户并发压测按单独的实施计划接入。

### 复用 Milvus Golden Volume

对于使用**单个 Docker 命名卷**保存完整 Milvus 状态的部署，可在物理记忆实例的 `preparation` 中配置 `golden_volume`。首次 `deploy` 执行 seed、索引就绪检查和 flush/compaction，停止 Memory 与 Vector 容器后复制卷并写入基线清单；随后重新启动服务并复查就绪。以后使用相同 Golden 名称部署时，平台先校验基线内容，再把 Golden 只读复制到新的部署专属 Runtime 卷，跳过 seed，并在运行前检查索引就绪。`undeploy` 只删除 Runtime 卷，保留 Golden 卷。

```yaml
vectors:
  milvus:
    image: {name: example/milvus:tag}
    container_port: 19530
    healthcheck: [CMD, /app/check-health]
    state_mounts: [{target: /var/lib/milvus}]
shared_memory_instances:
  mem0-common:
    memory: mem0
    vector: milvus
    preparation:
      seed: {enabled: true, target: memory, command: [python, /app/seed.py], timeout_seconds: 3600}
      readiness: {enabled: true, target: memory, command: [python, /app/index_ready.py]}
      golden_volume:
        name: milvus_locomo_golden
        helper_image: python:3.11-alpine
        collection: memory_001
        users: [user-001, user-002]
        count_per_user: 10000
        dimensions: 1024
        seed_version: seed-v1
        index: {type: HNSW, metric: L2, M: 16, efConstruction: 200}
        finalize: {enabled: true, target: memory, command: [python, /app/compact.py], timeout_seconds: 3600}
```

上例的命令和镜像仅示意：`seed` 必须返回 `inserted`、`deleted_dynamic: 0`、`deleted_seed: 0`，以及每个用户的 `user_id`、`validated_count` 和 `reused: false`；`finalize` 必须在 flush 和 compaction 完成后返回 `{"status":"complete","collections":[{"collection":"memory_001","state":"Completed"}]}`。`readiness` 必须验证当前镜像下 HNSW 索引已加载且稳定，并返回 `{"ready":true}`。辅助镜像需要 `python3`、`sh`、`cp -a`、`du`、`df` 和 `sync`。确保 Milvus 的全部持久化状态确实位于该单一命名卷；分散在多个卷或宿主目录的部署不能使用此配置。

匹配时比较 collection、用户列表、每用户行数、维度、seed 版本和索引参数；服务名称及 Milvus 镜像 ID 只记录在清单中，不阻止复用。封存时记录卷内全部目录、文件内容和符号链接的 SHA-256 摘要；复用前及复制后再次校验。旧版清单没有摘要，不能复用，需要使用新的 Golden 卷名重新构建。部署开始前也会拒绝已存在的同名 Runtime 卷，避免使用或清理遗留数据。Golden 发布通过 Docker daemon 上的同名临时容器互斥；如果进程被强制终止，需确认没有构建仍在运行，再清理带 `memory-bench.golden-lock` 标签的遗留容器。换镜像后的 Runtime 卷仍须通过当前部署的健康检查和索引就绪检查。Golden 卷不完整或基线不匹配时，部署在写入前失败；需要重建基线时请使用新的 Golden 卷名。`state.json` 的 `preparation.<实例>.golden_volume` 记录本次是 `built` 还是 `reused`、Runtime 卷名及复制耗时。对于已部署的 Mem0，可从 `.memory-bench/deployments/<部署名>/state.json` 中读取 `ports.<实例>.memory["8000/tcp"]`，设为 `MEM0_API_URL=http://127.0.0.1:<端口>`，再运行 `production-mem0-sample` 的 trace replay。回放产生的写入只进入 Runtime 卷；若要再次从同一基线测试，先 `undeploy` 并重新 `deploy`，不要复用已写入的 Runtime 卷。

Agent/Memory 的 `verify.command` 返回 JSON，至少包含 `version`、`endpoints`、`reachable` 和 `effective_parameters`。平台用它核对实际版本、依赖地址、连通性及允许覆盖的配置项生效值。敏感配置内容和 CLI 值不会写入状态或日志。`deploy status` 与 `run --deployment` 都复核容器、镜像、配置文件哈希和实际生效配置；发现漂移时拒绝运行。`undeploy` 仅清理部署状态记录归属的 Compose project、数据卷和生成文件。


## Managed Agent + memory-plugin runtimes

The deployment bridge is provider-neutral: it selects the memory-plugin manifest by
`agent.skill` and `memory.skill`. Provider-specific preparation stays in that skill;
the deployment core does not select memory systems by name.

Add `plugin_runtime` to an existing `agent_plugin` combination:

```yaml
combinations:
  - id: claw-ogmemory
    benchmark: locomo
    agent: claw
    memory: ogmemory
    memory_integration: agent_plugin
    data_path: ./datasets/locomo-small.json
    plugin_runtime:
      source_config: ./configs/openclaw-source.json
      upstream_plugin: ./vendor/ogmemory/openclaw_context_engine_plugin
```

Keep the existing `agents`, `memories`, storage, image, healthcheck and verification
sections. The Agent must expose its gateway port and reference the memory service
through `service_endpoints`. Remove the Agent's `config_files`, `config_mounts` and
`state_mounts` when using `plugin_runtime`: the adapter owns its private runtime
mounts. Paths above are relative to the deployment YAML. Source files and official
plugin implementation are not modified. Provide model/API configuration in the
source OpenClaw JSON; generated credential-bearing JSON files use mode 0600.

Run from the same working directory throughout:

```bash
memory-bench deploy --config deployment.yaml
memory-bench deploy status --deployment locomo-matrix
memory-bench run --deployment locomo-matrix --combination claw-ogmemory
memory-bench undeploy --deployment locomo-matrix
```

Use the YAML's actual `name` in place of `locomo-matrix`. `deploy` prepares the
private runtime before starting containers. `run --deployment` binds the actual
container ID, automatically selected loopback ports and plugin-specific variables,
then invokes the existing native workflow. That workflow still owns ingest, QA,
commit/readiness and finalize; deployment does not reimplement memory extraction.
The host's memory API URL is separate from the container-internal URL.

Native phase switching may restart the dedicated Agent. Its host port is selected
automatically at deployment and explicitly pinned in Compose so Docker cannot
reallocate it during a phase restart. If another process takes the selected port
before startup, deployment fails and rolls back; retry the deployment. After a run, deployment
accepts the new start timestamp only if the same container survives and the plugin
adapter confirms an unchanged, inactive runtime. A changed base configuration or
unfinished lifecycle makes the run fail and blocks reuse. Failed deployment rolls
back its own containers and files; `undeploy` removes only its recorded resources.
`undeploy` is not a deletion API for externally configured databases.

### Available preparation adapters and limits

| Memory system | Native integration | Deployment topology | Preparation inputs |
|---|---|---|---|
| oGMemory | Official context engine | Separate memory service | `source_config`, `upstream_plugin` |
| OpenViking | Official context engine | Separate memory service | `source_config`, `upstream_plugin` |
| Hindsight | Official plugin 1.2.0 | Separate memory service | `source_config`, `upstream_plugin` |
| JiuwenMemory | Native OpenClaw MCP tools | Separate MCP service | `source_config`; optional `options.mcp_path` (default `/mcp`) |
| Mem0 | Official `@mem0/openclaw-mem0@1.2.1` OSS SDK | Inside the Agent; no memory HTTP server | `source_config`, installed `upstream_plugin`; optional `top_k`, `timeout` |
| MemOS Local | Official `@memtensor/memos-local-plugin@2.0.8` | Inside the Agent; native HTTP viewer at port 18799 | `source_config`, `upstream_plugin`, `memory_config` |

Remote services use the existing `memories` service configuration. Set the
JiuwenMemory service's main `container_port` to its MCP endpoint, not a separate
REST API port. Its deployment creates two Agents: ingestion can only call
`memory_add`, and QA can only call `memory_search`. No replacement plugin is installed.

For **Mem0**, declare the actual embedded topology:

```yaml
memories:
  mem0:
    skill: mem0
    placement: agent
    client: {endpoint_env: MEM0_API_URL}
```

Do not specify a memory image, container port, healthcheck or a fictitious Agent
`service_endpoints: {MEMORY_URL: memory}`. No Mem0 HTTP URL is exported: the
unmodified official plugin uses its OSS SDK. Supply `mode: open-source` and `oss`
settings in the source OpenClaw JSON. Use an installed
`node_modules/@mem0/openclaw-mem0` package with its dependencies. If the SDK uses
managed vector/graph services, declare those endpoints on the Agent and enable
`allow_agent_storage_access`; its OSS settings must reference those actual services.

For **MemOS Local**, the memory HTTP endpoint belongs to the Agent container:

```yaml
memories:
  memos:
    skill: memos
    placement: agent
    container_port: 18799
    client: {endpoint_env: MEMOS_API_URL}
combinations:
  - id: claw-memos
    benchmark: locomo
    agent: claw
    memory: memos
    memory_integration: agent_plugin
    data_path: ./datasets/one-sample.json
    plugin_runtime:
      source_config: ./configs/openclaw-source.json
      upstream_plugin: ./vendor/memos-local-plugin
      memory_config: ./configs/memos.yaml
```

`memory_config` is the official MemOS YAML containing LLM/Embedding settings;
paths are relative to deployment.yaml. The adapter copies it into a private
runtime, enables native lightweight mode, disables hub/telemetry and exposes the
native viewer through the Agent's loopback-published port. It never reuses an old
SQLite database. Its existing test adapter supports **one sample per fresh
deployment**; datasets containing multiple samples are rejected before startup.
After a completed run, undeploy and deploy again for the next sample. The official
2.0.8 plugin retains native recall during ingestion, as disclosed by the existing
adapter. QA retains its native search/read audit policy.

All adapters use dedicated Agent instances and the existing memory-plugin
lifecycle. OpenViking phase changes are applied by restarting the owned Gateway;
compact still calls native `sessions.compact` inside that container. Hindsight
preserves per-bank isolation and native operation receipts. Source configs and
upstream plugin implementation are never edited. If OpenClaw would reject an
installation owned by another UID, deployment makes a private copy with unchanged
contents; it does not chown or chmod the shared installation. The copy is removed
with the deployment.

`plugin_runtime` cannot be combined with `gateway_pool`. This bridge does not
claim automatic provisioning of a concurrent per-sample Gateway pool. Embedded
memories cannot use `shared_memory_instances`, because they belong to their
individual Agent containers. Other future plugin pairs must declare
`entry.deployer`; unsupported pairs fail before creating containers.

### Adding another memory system

Declare `entry.deployer: scripts/deploy_runtime.py` in the existing memory-plugin
manifest and implement three Python functions:

1. `prepare(spec, context)` creates only the assigned `context.directory`. `spec`
   contains absolute `source_config`, optional `upstream_plugin`, `memory_config` and `options`;
   `context` contains the internal `memory_url`, `memory_port` and `gateway_port`.
   An embedded SDK with no HTTP endpoint receives an empty `memory_url`. Return
   `service` additions (`volumes`, `environment`, `labels`, optional `user`) and
   non-secret `metadata` used by subsequent checks.
2. `environment(binding, endpoints)` returns string environment variables for the
   existing workflow. `endpoints` contains the actual container ID, host gateway
   URL and host memory URL. Read secrets from the private runtime, not state.json.
3. `issues(binding)` returns a list of problems, or an empty list only when the
   runtime is unchanged and safely inactive. Do not ignore arbitrary config
   changes or an unfinished phase merely to make reuse pass.

Keep capture/recall policy, native hooks, receipts and cleanup semantics in the
existing plugin lifecycle. A new provider adapter does not require changes to
`deployment_run.py`, benchmark datasets, QA prompts or scoring.

The Agent image entrypoint must honor `OPENCLAW_CONFIG_PATH` and start OpenClaw
without replacing the generated plugin configuration. An image that bootstraps a
fixed memory provider needs a suitable entrypoint before it can be used here.

For embedded memory adapters, declare `MEMORY_PLACEMENT = "agent"` in the deployer.
`MAX_SAMPLES = 1` can declare a native single-sample constraint; configuration
validation uses the existing benchmark scenario builder to reject larger inputs.
The core does not branch on provider names.

Embedded SDKs do not have an independent `memory` profiling container. Their
process resources belong to the Agent container and cannot be reported as pure
memory-service CPU/RSS. Native phase transitions restart that container; existing
profilers may invalidate continuous captures on restart. Functional benchmarking
and native receipts do not imply validated continuous hardware profiling across
those restarts. Do not compare an Agent+SDK total against a standalone service's
CPU/RSS as if the measurement scopes were identical.

## 自动准备官方 npm 插件

支持官方 npm 包的插件可把原有 plugin_runtime.upstream_plugin 替换为：

    plugin_runtime:
      source_config: configs/openclaw.json
      expand_env: true
      npm_package:
        name: "@openviking/openclaw-plugin"
        version: "2026.5.8"
        network: default
        timeout_seconds: 900

upstream_plugin 与 npm_package 只能选择一个；原有手动路径行为不变。
版本必须精确到版本号，不接受 latest、版本范围或 Git URL。
安装在本次部署使用的 Agent 镜像内执行，保留完整依赖树，每个组合只安装一次，
多样本 Gateway 继续通过原适配器复制和校验官方包。

network 默认使用 Docker 默认网络。如部署机无法使用该网络，可显式设置 host
（Linux）；不会自动修改宿主机网桥。镜像必须预先准备，安装容器不会隐式拉取镜像。
local_images_only 约束镜像，不代表 npm 离线安装；npm_package 需要访问 npm 仓库。
完全离线时继续使用准备好完整依赖的 upstream_plugin。

Hindsight 官方包如需兼容 peer dependencies，可配置 legacy_peer_deps: true。
MemOS 等含原生依赖的插件，Agent 镜像必须能下载匹配的预编译包或具备编译工具。
缺少 make 等依赖时准备会失败，不跳过安装脚本，也不会修改官方代码。

安装日志保存在命令工作目录 runs/plugin-preparation/ 中（0600），即使部署失败回滚也保留。
超时或失败会清理本次安装容器，不继续启动未完成的插件。
插件文件仍归本次部署所有，沿用既有部署清理和指纹检查。

此能力只处理 npm 插件准备。oGMemory 源码插件继续填写 upstream_plugin，
Jiuwen 内置 MCP 不需要 npm 包；原生后端配置生成仍按各系统说明准备。

已在 Linux ARM64 使用 OpenClaw 2026.6.9 和
@openviking/openclaw-plugin@2026.5.8 完成真实自动安装、部署、
一段 LoCoMo 历史和一道 QA 验证；这不代表所有 npm 包均已重测。
其它官方包仍由各自现有适配器执行版本、能力和依赖校验。

## 平台内置文件挂载

config_mounts 支持受限的 builtin 文件来源，例如：

    config_mounts:
      - builtin: token_proxy
        target: /app/token_proxy.py

它引用当前安装的 Workload 自带文件，省去用户机器的源码绝对路径。
目前只允许 token_proxy，不支持任意模块名或路径。
source 与 builtin 互斥，内置文件只能作为只读配置挂载，不能作为 state_mounts。
部署状态保存文件摘要，文件变化后要求重建部署。
原来的 source 文件/目录挂载保持不变。

Jiuwen 示例用它启动既有的 source_id 指导代理，并由模板生成 MCP 鉴权配置；
独占一键实验会自动导入已观测用量，详见 [Token 统计说明](token-usage-accounting-design.md)。
