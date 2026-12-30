# 用已有记忆服务运行评测

在 Linux 主机上打开 Bash，完成平台安装和数据准备后，选择 [DeepSeek Harness](#deepseek-harness) 或 [OpenClaw](#openclaw)。请确认记忆服务和评分模型可访问。若使用 Embedding，请在记忆服务中配置模型、地址、密钥及匹配的向量维度。以下命令在同一终端执行。

```bash
git clone https://gitcode.com/opengauss/openGauss-MemoryWorkload
cd openGauss-MemoryWorkload
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
memory-bench run --help >/dev/null
```

默认运行 LoCoMo。在仓库根目录下载所选数据（选择一组命令）。

```bash
mkdir -p data
# LoCoMo 全量
curl -fL --retry 3 https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json -o data/locomo10.json
```

```bash
mkdir -p data
# LongMemEval S
curl -fL --retry 3 https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/longmemeval_s_cleaned.json -o data/longmemeval_s_cleaned.json
```

BEAM 使用官方会话和逐题评分规则。下面从 Hugging Face 的 `100K` split 导出一条完整会话供首次测试。已有 BEAM JSON 或 JSONL 时，只需安装评分依赖 `python -m pip install -e '.[beam]'`，并将 DATA_PATH 指向自己的文件。[官方数据集](https://huggingface.co/datasets/Mohammadta/BEAM)

```bash
mkdir -p data
python -m pip install -e '.[beam]' datasets
python - <<'PYTHON'
import json
from pathlib import Path
from datasets import load_dataset

rows = load_dataset("Mohammadta/BEAM", split="100K", streaming=True)
row = next(iter(rows))
sample = {key: row[key] for key in ("conversation_id", "chat", "probing_questions")}
Path("data/beam-one.json").write_text(json.dumps([sample], ensure_ascii=False), encoding="utf-8")
PYTHON
```

| 目标 | .env 的 BENCHMARK_ID | DATA_PATH（相对示例目录） | 评分配置 |
|---|---|---|---|
| LoCoMo | `locomo` | `../../data/locomo10.json` | 填写 `LOCOMO_BASE_URL`、`LOCOMO_METRIC_MODEL`、`LOCOMO_API_KEY` |
| LongMemEval | `longmemeval` | `../../data/longmemeval_s_cleaned.json` | 取消注释并填写 `LONGMEMEVAL_BASE_URL`、`LONGMEMEVAL_METRIC_MODEL`、`LONGMEMEVAL_API_KEY` |
| BEAM | `beam` | `../../data/beam-one.json` | 取消注释并填写 `BEAM_BASE_URL`、`BEAM_METRIC_MODEL`、`BEAM_API_KEY` |

自备文件也可使用绝对路径。LoCoMo 使用 conversation 和 QA 格式。LongMemEval 每条记录包含一个问题、参考答案和带日期的 haystack sessions。更换同格式的样本集只改 DATA_PATH。评测结果比较时请记录实际使用的文件。[LongMemEval 数据文件](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/tree/main)

已有 oGMemory 服务使用实例当前运行的版本。需要为 OpenClaw 从官方 `master` 准备同版本的测试服务和插件时，按[部署并测试](deploy-and-test.md)的 oGMemory 源码构建步骤操作。

完成上述准备后，在仓库根目录选择下面一个模式和一个记忆系统。每个例子通过 `MEMORY_BACKEND` 指定本次后端。模板中的示例地址、密钥和路径须换为当前服务的值；已在 Shell 导出的其他同名变量优先于配置文件。

## DeepSeek Harness

在宿主机上安装[官方 SDK](https://github.com/deepseek-ai/deepseek-harness)，无需 OpenClaw Gateway。以下命令从仓库根目录执行，使用上面激活的虚拟环境。

```bash
python -m pip install -e '.[deepseek-harness]'
dir=examples/existing-services
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
export DEEPSEEK_API_KEY='替换为答题模型密钥'
export DEEPSEEK_MODEL=deepseek-v4-flash
# 使用兼容代理时填写，默认使用 SDK 官方地址
# export DEEPSEEK_BASE_URL=https://your-provider.example/v1
memory-bench validate --agent deepseek-harness
```

检查输出中 `agent.status` 为 `ok`。这一步会实际请求一次答题模型。Harness 实验文件均通过 `DSH_SDK_VERSION` 显式选择兼容插件的预发布版 `0.2.1rc2`。直接使用 `run` 参数时可传 `--version-override deepseek-harness=0.2.1rc2`。未指定时按官方最新正式版解析，无法解析或版本不兼容时会终止评测。此版本使用 Messages 流式协议，以上代理示例会请求 `/v1/messages`。仅提供 Chat Completions 的代理无法用于该答题路径。

编辑 `examples/existing-services/.env`，按上表填写数据集和 Judge 配置，忽略 `OPENCLAW_*`。首次验证可设置 `BENCHMARK_ID=locomo` 和 `DATA_PATH=../../memory_bench_platform/tests/fixtures/locomo_minimal.json`。评测会写入记忆，请使用专用测试服务。

| 所选服务 | 需要配置的变量 |
|---|---|
| oGMemory 直连或插件 | `OGMEM_API_URL`（如 `http://127.0.0.1:8090`）和服务要求的 `OGMEM_API_KEY` |
| Mem0 OSS 直连 | `MEM0_API_URL`（如 `http://127.0.0.1:8000`），按接口设置 `MEM0_HTTP_PROFILE=server` 或 `benchmark`，需要认证时填写 `MEM0_API_KEY` |
| Mem0 插件 | `MEM0_API_URL` 填写 Mem0 REST 根地址。启用鉴权时填写 `MEM0_API_KEY`，通过 `X-API-Key` 发送。 |

### Harness 直连

Workload 写入历史、等待就绪并检索，每道题将召回证据和问题交给 Harness。先设置 `cfg`，再按服务选择一条运行命令。

```bash
cfg=examples/existing-services/experiment-deepseek-harness.yaml
MEMORY_BACKEND=ogmemory memory-bench run --config "$cfg"
MEMORY_BACKEND=mem0 memory-bench run --config "$cfg"
```

### Harness 插件模式

#### Harness 与 oGMemory

oGMemory 模式直接加载官方 Cordis 插件，由插件负责写入、检索和组装上下文。Workload 按运行和样本分配独立身份，串行执行样本。历史阶段只开启自动捕获，QA 阶段关闭捕获、开启自动召回。插件采用官方检索配置，`OGMEM_COMPOSE_TOKEN_BUDGET` 仅适用于直连。

先在同一终端[安装 Harness 插件公共依赖](deploy-and-test.md#harness-插件公共依赖)，保留 `DSH_PLUGIN_DIR` 和 `DSH_PLUGIN_NODE_MODULES`。使用已有服务时不需要执行 Docker 命令。

该插件为实验性开发构建。接受该构建时，继续[安装 oGMemory 官方插件](deploy-and-test.md#安装-ogmemory-官方插件)，保留同一终端导出的 `DSH_ALLOW_DEV_PLUGIN=true`，然后回到这里运行评测。远程服务建议使用 HTTPS。仅在可信测试网络中使用明文 HTTP 时设置 `DSH_ALLOW_INSECURE_HTTP=true`。

```bash
memory-bench run --config examples/existing-services/experiment-deepseek-harness-plugin.yaml
```

历史回合由插件调用 `after_turn`，QA 通过 `compose` 自动召回。评测关闭显式工具和额外的 Trace 上报，无需手动执行 compact。

#### Harness 与 FastMCP

使用官方 Mem0 OSS Server 或[示例 Benchmark HTTP 服务](deploy-and-test.md#mem0-images)。服务需提供 `GET /openapi.json`、同步写入 `POST /memories` 和 `POST /search`，写入默认开启记忆抽取。建议与直连统一使用 `mem0ai==2.2.1`，外部 SDK 版本需由服务维护者确认。远端使用 HTTPS 或本地隧道。使用同一 Python 环境安装 FastMCP 并执行评测。

```bash
python -m pip install -e '.[deepseek-harness,mem0-mcp]'
export MEM0_API_URL=http://127.0.0.1:8000
memory-bench run --config examples/existing-services/experiment-deepseek-harness-mem0-plugin.yaml
```

每个回合由 Harness 启动本地 FastMCP。写入仅开放 `add_memories`，QA 仅开放 `search_memories`。按运行和样本隔离用户。插件使用服务默认检索上限，不读取直连的 `MEM0_TOP_K`。外部记忆由服务维护者清理，服务端模型消耗需另行采集。

Harness 用户可直接[查看结果与保留的数据](#查看结果与保留的数据)。

## OpenClaw

准备已配置回答模型并启用 `/v1/responses` 的 Gateway。`/readyz` 只能确认 Gateway 就绪，按下方所选模式检查实际请求。

### backend_direct：连接已有记忆 API

在 `.env` 中将 `OPENCLAW_STATE_DIR` 设为当前 Gateway 状态目录在宿主机上的绝对路径。未设置时默认读取 `~/.openclaw`。若远程 Gateway 的状态目录不可访问，请显式填写 `OPENCLAW_STATE_DIR=`，避免误读本机会话。此时 Agent 的 Token 统计依赖响应中的 `usage`，可能缺少中间调用的用量。

Workload 自动识别旧版 `sessions.json` / JSONL 和新版 OpenClaw SQLite 会话库。使用 SQLite 时需能读取数据库及 WAL，并能在对应 Agent 目录创建 `.memory-bench-transcripts` 用于保存 JSONL 快照。原库只读，快照含对话内容，请按评测数据保管。升级后重新执行上面的安装命令以安装 `zstandard`。

下面每个例子都使用 `.env`。选择已关闭记忆插件自动写入与召回的回答 Gateway，填写从 Workload 主机可达的 `OPENCLAW_GATEWAY_URL` 和访问令牌 `OPENCLAW_GATEWAY_TOKEN`。填写所选数据集的 `DATA_PATH`、`BENCHMARK_ID` 和评分模型三项配置（见上表），再按下方说明启用对应服务的变量，删除变量前的 `#` 并填写真实值。

先在当前 Bash 定义连接检查，下面的示例会调用它。检查数据文件和 `/readyz`，并发送一次简短回答请求验证令牌。

```bash
check_answer_gateway() {
python - "examples/existing-services" ".env" <<'PYTHON'
import json, os, sys, urllib.request
from pathlib import Path
from dotenv import dotenv_values

root = Path(sys.argv[1])
cfg = {**dotenv_values(root / sys.argv[2], interpolate=False), **os.environ}
data = (root / cfg["DATA_PATH"]).resolve(strict=True)
url = cfg["OPENCLAW_GATEWAY_URL"].rstrip("/")
with urllib.request.urlopen(url + "/readyz", timeout=10) as r:
    print("Gateway ready", r.status, "dataset", data)
body = json.dumps({"model": "openclaw", "input": "Reply OK.", "stream": False}).encode()
req = urllib.request.Request(url + "/v1/responses", data=body, headers={
    "Authorization": "Bearer " + cfg["OPENCLAW_GATEWAY_TOKEN"], "Content-Type": "application/json"})
with urllib.request.urlopen(req, timeout=120) as r:
    response = json.load(r)
    if response.get("status") != "completed":
        raise SystemExit("Gateway response did not complete")
    print("Gateway response completed")
PYTHON
}
```

#### oGMemory · backend_direct

在 `.env` 填宿主机可访问的 `OGMEM_API_URL` 和服务密钥 `OGMEM_API_KEY`。

```bash
(
set -eu
dir=examples/existing-services
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
vi "$dir/.env"
check_answer_gateway
MEMORY_BACKEND=ogmemory memory-bench run --config "$dir/experiment.yaml"
)
```

#### OpenViking · backend_direct

启用并填写 `OPENVIKING_API_URL`、`OPENVIKING_API_KEY`、`OPENVIKING_ACCOUNT_ID`、`OPENVIKING_USER_ID`、`OPENVIKING_BIN`。Workload 主机须安装与服务匹配的 `ov` 命令。 首次使用时先选择显示语言。英文界面可用 `ov language en`。

```bash
(
set -eu
dir=examples/existing-services
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
vi "$dir/.env"
# 首次使用 ov 时设置显示语言。已设置且想沿用时可跳过此行。
ov language zh-CN
ov --help >/dev/null
check_answer_gateway
MEMORY_BACKEND=openviking memory-bench run --config "$dir/experiment.yaml"
)
```

#### Mem0 · backend_direct

启用 `MEM0_API_URL`，将 `MEM0_HTTP_PROFILE` 设为该 OSS 服务对应的 `server` 或 `benchmark`；启用鉴权时填写 `MEM0_API_KEY`。

```bash
(
set -eu
dir=examples/existing-services
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
vi "$dir/.env"
check_answer_gateway
MEMORY_BACKEND=mem0 memory-bench run --config "$dir/experiment.yaml"
)
```

#### MemOS · backend_direct

启用 `MEMOS_API_URL`，指向已启用 scheduler 和任务状态查询的 MemOS product API；按服务要求填写 `MEMOS_API_KEY`。
新样本首次写入若未返回记忆 ID，报告会标记写入未确认。

```bash
(
set -eu
dir=examples/existing-services
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
vi "$dir/.env"
check_answer_gateway
MEMORY_BACKEND=memos memory-bench run --config "$dir/experiment.yaml"
)
```

#### JiuwenMemory · backend_direct

启用 `JIUWENMEMORY_API_URL`、`JIUWENMEMORY_ORG`、`JIUWENMEMORY_USER`，根地址去掉 `/v1` 或 `/mcp`；按服务要求填写 `JIUWENMEMORY_API_KEY`。

```bash
(
set -eu
dir=examples/existing-services
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
vi "$dir/.env"
check_answer_gateway
MEMORY_BACKEND=jiuwenmemory memory-bench run --config "$dir/experiment.yaml"
)
```

#### Hindsight · backend_direct

启用 `HINDSIGHT_API_URL`，填写宿主机可访问的服务根地址；启用鉴权时填写 `HINDSIGHT_API_KEY`。

```bash
(
set -eu
dir=examples/existing-services
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
vi "$dir/.env"
check_answer_gateway
MEMORY_BACKEND=hindsight memory-bench run --config "$dir/experiment.yaml"
)
```

### agent_plugin：连接已有插件 Gateway

#### 复用专用 Gateway

在专用 Gateway 的 Docker 主机上执行。Workload 会切换写入与只读 QA 配置并重启该容器，请独占使用。若尚未部署 oGMemory，请先按[单独部署并复用 Gateway](deploy-and-test.md#单独部署并复用-ogmemory-gateway)准备服务。

查询自己的容器、宿主端口和运行目录。配置 `OPENCLAW_GATEWAY_URL` 时使用 `http://127.0.0.1:宿主映射端口`。

```bash
docker ps --filter label=memory-bench.runtime --format 'table {{.Names}}	{{.Ports}}'
read -rp '本次测试专用的 Gateway 容器名: ' gw
runtime=$(docker inspect -f '{{index .Config.Labels "memory-bench.runtime"}}' "$gw")
if ! test -r "$runtime/openclaw.json" || ! test -d "$runtime/state"; then
  echo "未找到配置或状态目录，请核对 Gateway 容器和宿主机挂载。" >&2
  exit 1
fi
docker inspect -f '{{range .Mounts}}{{println .Source "->" .Destination}}{{end}}' "$gw"
docker port "$gw"
printf '运行目录 %s\n' "$runtime"
```

下面每个例子都使用 `.env.plugin`。填写 `OPENCLAW_CONFIG_PATH`（运行目录下的 `openclaw.json`）、`OPENCLAW_STATE_DIR`（同目录下的 `state`）、`OPENCLAW_GATEWAY_URL`（宿主映射地址）和 `OPENCLAW_GATEWAY_TOKEN`（`gateway.auth.token`）。填写所选数据集的 `DATA_PATH`、`BENCHMARK_ID` 和评分模型三项配置（见上表），再按下方说明启用对应服务的变量，删除变量前的 `#` 并填写真实值。

先在当前 Bash 定义连接检查，下面的示例会调用它。只访问 `/readyz`，避免预检消息进入历史。

```bash
check_plugin_gateway() {
python - "examples/existing-services" ".env.plugin" <<'PYTHON'
import json, os, sys, urllib.request
from pathlib import Path
from dotenv import dotenv_values

root = Path(sys.argv[1])
cfg = {**dotenv_values(root / sys.argv[2], interpolate=False), **os.environ}
data = (root / cfg["DATA_PATH"]).resolve(strict=True)
url = cfg["OPENCLAW_GATEWAY_URL"].rstrip("/")
with urllib.request.urlopen(url + "/readyz", timeout=10) as r:
    print("Gateway ready", r.status, "dataset", data)
PYTHON
}
```

#### oGMemory · agent_plugin

oGMemory 插件评测仅支持 OpenClaw 的 `main` Agent。请保留默认配置 `runtime.agent_id: main`。如果 `agents.list` 使用环境变量，请确认 Gateway 容器内展开后的 Agent 列表包含 `main`。Agent 注册状态由 OpenClaw 在请求时校验。不同样本通过独立的 `accountId` 和 `userId` 隔离记忆。

填写 `OGMEM_GATEWAY_CONTAINER`、`OGMEM_PLUGIN_STATE_FILE`（运行目录下的 `phase.json`）、`OGMEM_API_URL` 和 `OGMEM_API_KEY`。

```bash
(
set -eu
dir=examples/existing-services
test -f "$dir/.env.plugin" || install -m 600 "$dir/.env.plugin.example" "$dir/.env.plugin"
vi "$dir/.env.plugin"
check_plugin_gateway
MEMORY_BACKEND=ogmemory memory-bench run --config "$dir/experiment-plugin.yaml"
)
```

#### OpenViking · agent_plugin

启用 `OPENVIKING_GATEWAY_CONTAINER`、`OPENVIKING_DEPLOYMENT_RUNTIME`、`OPENVIKING_PLUGIN_API_URL`、`OPENVIKING_PLUGIN_API_KEY`。使用部署模板生成的运行目录、宿主机可访问的 API 和插件使用的密钥。

```bash
(
set -eu
dir=examples/existing-services
test -f "$dir/.env.plugin" || install -m 600 "$dir/.env.plugin.example" "$dir/.env.plugin"
vi "$dir/.env.plugin"
check_plugin_gateway
MEMORY_BACKEND=openviking memory-bench run --config "$dir/experiment-plugin.yaml"
)
```

#### Mem0 · agent_plugin

启用 `MEM0_GATEWAY_CONTAINER` 和 `MEM0_PLUGIN_STATE_FILE`（运行目录下的 `phase.json`）。确认官方插件已连接本次测试的向量库。

```bash
(
set -eu
dir=examples/existing-services
test -f "$dir/.env.plugin" || install -m 600 "$dir/.env.plugin.example" "$dir/.env.plugin"
vi "$dir/.env.plugin"
check_plugin_gateway
MEMORY_BACKEND=mem0 memory-bench run --config "$dir/experiment-plugin.yaml"
)
```

#### MemOS · agent_plugin

启用 `MEMOS_LOCAL_GATEWAY_CONTAINER`、`MEMOS_LOCAL_RUNTIME_DIR`、`MEMOS_LOCAL_VIEWER_URL`。Viewer 使用容器 18799 对应的宿主端口；准备未被前一次 run 占用的专用运行目录和 SQLite。

```bash
(
set -eu
dir=examples/existing-services
test -f "$dir/.env.plugin" || install -m 600 "$dir/.env.plugin.example" "$dir/.env.plugin"
vi "$dir/.env.plugin"
check_plugin_gateway
MEMORY_BACKEND=memos memory-bench run --config "$dir/experiment-plugin.yaml"
)
```

#### JiuwenMemory · agent_plugin

启用 `JIUWEN_MCP_GATEWAY_CONTAINER`、`JIUWENMEMORY_DEPLOYMENT_RUNTIME`、`JIUWENMEMORY_MCP_URL`。MCP 地址取 `openclaw.json` 中 `mcp.servers.jiuwen.url` 原值，须从 Gateway 容器可达。

```bash
(
set -eu
dir=examples/existing-services
test -f "$dir/.env.plugin" || install -m 600 "$dir/.env.plugin.example" "$dir/.env.plugin"
vi "$dir/.env.plugin"
check_plugin_gateway
MEMORY_BACKEND=jiuwenmemory memory-bench run --config "$dir/experiment-plugin.yaml"
)
```

#### Hindsight · agent_plugin

启用 `HINDSIGHT_GATEWAY_CONTAINER`、`HINDSIGHT_PLUGIN_RUNTIME`、`HINDSIGHT_PLUGIN_API_URL`。保留已验证的官方插件挂载和 `provenance.json`，填写宿主可访问的 API。

```bash
(
set -eu
dir=examples/existing-services
test -f "$dir/.env.plugin" || install -m 600 "$dir/.env.plugin.example" "$dir/.env.plugin"
vi "$dir/.env.plugin"
check_plugin_gateway
MEMORY_BACKEND=hindsight memory-bench run --config "$dir/experiment-plugin.yaml"
)
```

## 查看结果与保留的数据

已有的记忆服务及 OpenClaw Gateway 会保留。测试写入的记忆可能留在后端；如需从空数据开始，请使用专用测试实例或该后端支持的独立数据空间。报告和日志保存在本次运行目录。

即使命令退出码为 0，也请先[检查评测有效性](README.md#检查评测有效性)，再看 `benchmark_score`。逐题结果在 `reports/case_results.json`。使用 JiuwenMemory 插件时，还要检查 `artifacts/memory_plugin/openclaw-jiuwenmemory/` 的回执。写入看 `ingest_verified`，问答看 `recall_verified`；仅有搜索调用次数不足以确认召回成功。

BEAM 的 `benchmark_score` 是按类别计算的宏平均分。需要分类明细时，将下方路径设为本次运行目录。

```bash
read -rp "本次运行目录: " run_dir
memory-bench score-run --benchmark beam --run-dir "$run_dir"
```

分类得分在 `reports/beam_scores.json`，同时核对已评分题数和总题数。[BEAM 评分说明](../docs/beam.md)

## 已有服务的记忆侧 Token（默认开启）

两个模式默认开启 Token 统计并按后端选择采集方式。直连填写 `.env`，插件填写 `.env.plugin`；已有旧版配置文件时，将新版模板末尾的 Token 配置段同步过去。Agent 和 Judge 继续使用原有模型地址。

| 记忆系统 | 怎样采集 |
|---|---|
| oGMemory | 在 `MEMORY_BENCH_OGMEMORY_CONTAINER` 填写本轮独占的记忆服务容器名，共享实例留空。Workload 通过已配置的记忆 API 读取本轮前后的计数器。 |
| OpenViking | 默认读取抽取任务回执中的 LLM 和 Embedding 用量，只覆盖返回用量的任务。 |
| Mem0、MemOS、JiuwenMemory、Hindsight | 使用专供本轮的 Workload 模型代理，让记忆服务或插件的 LLM 和用到的 Embedding 请求经过代理。将 `MEMORY_BENCH_TOKEN_PROXY_AUDIT_DIR` 填为代理为本轮创建的、Workload 主机可读写的独占审计目录。仅填写变量不会改变服务路由。[代理启动示例](../docs/hindsight-backend-direct.md) |

仅关闭记忆侧采集可设置 `MEMORY_BENCH_MEMORY_TOKEN_SOURCE=off`；关闭全部 Token 统计可设置 `MEMORY_BENCH_TOKEN_USAGE=0`。若缺少专用计数器或代理数据，记忆侧用量会显示为未观测。

### 查看插件 QA 的回执验证

`reports/case_results.json` 的 `qa_memory_verification` 标注该题的插件证据。
`verified` 表示回执已确认，`unverified` 表示回执缺失或无法关联，
`violation` 表示已确认违反评测条件。
Harness 的 Mem0 插件在 QA 缺少搜索回执或无法配对时保留已完成的答案，标记为 `unverified`。调用未授权工具、参数违规或服务明确返回错误时标记为 `violation`。历史写入必须取得已确认的回执。

Harness 已完成的违规 QA 保留答案和诊断评分。报告将该题计入 `violations`，并以 `qa_memory_access_violation` 标记本次评测无效，正式分数 `benchmark_score` 为空。

Harness 的 oGMemory 插件通过本机临时记录器转发请求，归档操作路径和状态码。`verified` 表示检索请求成功，不能证明结果非空。未观察到成功请求时标记为 `unverified`，保留已完成的评分。每段历史和每道 QA 各启动一个独立进程，时延包含冷启动。可在 `reports/token_summary.md` 查看 `agent_ingest` 和 `agent_qa`，记忆服务内部用量需另行采集。

使用 OpenClaw 时，Mem0 在本题日志窗口产生多条无法关联的回执时，正常回答仍可评分。
MemOS 成功读取本题搜索未命中的原文时，评分只用于诊断。

在 `reports/summary.json` 的 `resource_summary.evaluation.qa_memory_verification`
中查看已评分题的准确率（`answered`）、通过记忆路径验证的题目准确率（`verified`）
和回执验证覆盖率（`verified_coverage`）。存在未验证或违规题时，整轮
`benchmark_score` 为空，`raw_benchmark_score` 保留本轮已评分题的结果。
Agent 请求失败、明确的后端失败或无法完成安全收尾时，仍按运行失败处理。

## 结果示例：准确率和 Token 消耗

下面是 oGMemory 的一次 LoCoMo 单题实测（`agent_plugin`）。打开本次运行目录下的 `reports/summary.json` 看评分，打开 `reports/token_summary.md` 看用量。

| 指标 | 本次结果 | 怎么读 |
|---|---|---|
| 准确率 | **100%（1/1）** | `benchmark_score=1.0`，本次只测了 1 道题。 |
| 评分覆盖率与有效性 | **100%，有效** | `evaluation_coverage=1.0` 表示所有应评分题目都已评分，`run_validity.valid=true` 表示通过运行检查。正式分数为空时，先查 `run_validity.reasons`。 |
| 已观测系统 LLM Token | **13,511** | Agent 写入历史 4,948，Agent 回答 8,563；记忆侧 LLM 未观测。对应 `token_summary.json` 的 `observed_system_llm_tokens`。 |

**比较用量时先看采集范围。** Judge 用量排除在系统统计之外，Embedding 单列。本例的 `complete_system_llm_tokens=null` 表示无法确认完整消耗；未观测的调用不能按 0 计算。比较两次结果时，应使用相同题集，并核对两份 Token 报告覆盖的调用阶段。
