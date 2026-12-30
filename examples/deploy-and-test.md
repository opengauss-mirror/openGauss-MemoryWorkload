# 部署服务并运行记忆评测

Workload 使用 Docker Compose v2 创建测试容器，完成历史写入、QA 和评分，自动清理本次部署。以下命令在 Linux 的 Bash 中执行。

先在 Linux 上完成一次平台安装和数据准备，再选择 [DeepSeek Harness](#deepseek-harness) 或 OpenClaw 的部署示例。命令均从仓库根目录运行。

示例默认使用 OpenClaw 2026.6.9。换镜像时，先在当前终端设置 `export OPENCLAW_IMAGE=你的镜像名:标签`，并确保镜像包含 `openclaw`、Node.js、`sh`、`mktemp` 和 `cp`。默认通过 `openclaw --version` 识别版本，仍会检查 Gateway 就绪状态和服务连通性。要严格复现实验，可同时设置 `export OPENCLAW_EXPECTED_VERSION=2026.6.9`，版本不符会停止部署。使用第三方插件时还需确认插件支持所选镜像。

标准 Gateway 每次启动都会把 Workload 生成的配置复制到容器内的临时目录。OpenClaw 可自行迁移副本，重启后会重新读取当前阶段的配置。已有部署需先清理再重新部署才能使用这个启动方式。

安装平台并准备数据。已有 LoCoMo 格式数据时可跳过下载，在 .env 中把 DATA_PATH 指向该文件。安装后按下表选择数据。

```bash
git clone https://gitcode.com/opengauss/openGauss-MemoryWorkload
cd openGauss-MemoryWorkload
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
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

自备文件也可使用绝对路径。LoCoMo 使用 conversation 和 QA 格式；LongMemEval 每条记录包含一个问题、参考答案和带日期的 haystack sessions。更换同格式的样本集只改 DATA_PATH。评测结果比较时请记录实际使用的文件。[LongMemEval 数据文件](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/tree/main)

部署需要 Docker Compose v2 和与主机架构匹配的镜像。以下按 LoCoMo 全量示范。每段都会打开对应系统的 `.env`，填写 `LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY`（容器可访问的模型）及 `LOCOMO_BASE_URL`、`LOCOMO_METRIC_MODEL`、`LOCOMO_API_KEY`（评分模型）。切换数据集时按上表更换数据和评分配置。每个示例在新的 Bash 中运行时，先进入仓库并激活 `.venv`；避免沿用其他实验导出的同名变量。

使用代理时，Workload 会把同一 Compose 网络内的服务名和回环地址追加到容器的 `NO_PROXY` / `no_proxy`，并保留环境或服务配置中已有的条目。

## DeepSeek Harness

Harness 使用[宿主机 Agent 配置](../docs/deployment-yaml.md#宿主机-agent)，Compose 只部署记忆服务和依赖。无需 OpenClaw 镜像或 Gateway。先在当前虚拟环境中执行以下命令。

```bash
python -m pip install -e '.[deepseek-harness]'
docker compose version
```

Harness 实验示例在 `environment` 中显式选择 `DSH_SDK_VERSION: "0.2.1rc2"`，使用与插件兼容的官方预发布版。版本与本机安装不一致时会终止评测。两个 oGMemory 实验共用 `deployment.yaml`，部署名和模式由各自的实验文件提供。请勿在 Shell 或 `.env` 中覆盖 `DSH_OGMEMORY_DEPLOYMENT` 和 `DSH_OGMEMORY_MODE`。

在所选目录的 `.env` 中填写 `DEEPSEEK_API_KEY`、`DEEPSEEK_MODEL`。使用代理时设置支持 Messages 流式协议的 `DEEPSEEK_BASE_URL`。`LLM_*` 和 `EMBEDDING_*` 供记忆服务使用，填写容器可访问的地址和正确的向量维度。按上表配置数据和 Judge。首次验证可用 `DATA_PATH=../../memory_bench_platform/tests/fixtures/locomo_minimal.json`。实验自动分配宿主机端口并清理本次创建的容器。

### oGMemory 直连或官方插件

准备支持向量扩展的 openGauss 镜像，填写 `OPENGAUSS_IMAGE`、`DB_PASSWORD`、`OGMEM_API_KEY`。使用本地构建的 oGMemory 镜像时修改 `MEMORY_IMAGE` 并跳过拉取。

```bash
dir=examples/ogmemory-deepseek-harness
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
vi "$dir/.env"
docker pull swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/ogmemory:20261117
```

直连模式执行以下命令。

```bash
memory-bench experiment --config examples/ogmemory-deepseek-harness/experiment-direct.yaml
```

使用插件模式时，在同一终端完成下面两步安装，保留导出的 `DSH_PLUGIN_NODE_MODULES`。

#### Harness 插件公共依赖

使用 Linux、Node.js 24、npm、Git 和 tar。从 Workload 根目录在同一 Bash 中执行。先准备公共依赖，再安装 oGMemory 插件。插件目录可以复用。

```bash
export DSH_PLUGIN_DIR="$HOME/.local/share/memory-bench/dsh-0.2.1"
export DSH_PLUGIN_NODE_MODULES="$DSH_PLUGIN_DIR/node_modules"
mkdir -p "$DSH_PLUGIN_DIR"
npm install --prefix "$DSH_PLUGIN_DIR" --ignore-scripts --save-exact \
  @deepseek-ai/cordis@4.0.5 @deepseek-ai/dsh-agent@0.2.1-rc.2 \
  @deepseek-ai/dsh-session@0.2.1-rc.2 @deepseek-ai/dsh-system-prompt@0.2.1-rc.2 \
  @deepseek-ai/dsh-tools@0.2.1-rc.2 @deepseek-ai/dsh-llm@0.2.1-rc.2 @deepseek-ai/dsh-scope@0.2.1-rc.2
```

#### 安装 oGMemory 官方插件

以下是**实验选项**。该插件由官方开发提交构建，未作为正式 release 验证。只有明确接受该构建时才设置 `DSH_ALLOW_DEV_PLUGIN=true`。Workload 校验安装包的版本、清单及 JavaScript 源码摘要，在运行契约和分析报告中标记非正式构建。直连无需设置此变量。

根据[官方说明](https://gitcode.com/opengauss/oGMemory/tree/dev/plugins/deepseek-harness)，从固定的 dev 提交打包适配 Harness 0.2.1-rc.2 的插件。使用项目依赖固定的 SDK 0.2.1rc2，Harness 0.3.0rc2 会停用此版本的插件。

```bash
export DSH_ALLOW_DEV_PLUGIN=true
src=$(mktemp -d)
git clone -b dev https://gitcode.com/opengauss/oGMemory.git "$src"
git -C "$src" checkout f70ba22a689c49c971bf2bf5eed699244b5a016b
(cd "$src/plugins/deepseek-harness" && node scripts/pack.mjs 0.2.1-rc.2)
cp "$src/plugins/deepseek-harness/dist/opengauss-ogmemory-dsh-plugin-0.2.1.tgz" "$DSH_PLUGIN_DIR/"
npm install --prefix "$DSH_PLUGIN_DIR" --ignore-scripts --save-exact \
  "$DSH_PLUGIN_DIR/opengauss-ogmemory-dsh-plugin-0.2.1.tgz"
```

已有 oGMemory 服务的用户请返回[已有服务评测](existing-services.md#harness-与-ogmemory)。一键部署用户执行以下命令，服务地址由 Workload 自动提供。

```bash
memory-bench experiment --config examples/ogmemory-deepseek-harness/experiment.yaml
```

### Mem0 OSS 直连

先查看[直连参数并准备 Mem0 镜像](#mem0-images)，保留 `MEM0_HTTP_PROFILE=benchmark`。需要测试 Agent 主动调用工具时，使用下方的 FastMCP 示例。

```bash
dir=examples/mem0-deepseek-harness
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
vi "$dir/.env"
memory-bench experiment --config "$dir/experiment-direct.yaml"
```

### Mem0 与 FastMCP

`agent_plugin` 和直连共用[同一套 Mem0 镜像和 Qdrant](#mem0-images)，请先按链接准备镜像。示例使用 Mem0 官方 Benchmark HTTP 服务和 `mem0ai==2.2.1`。在运行 Workload 的 Python 环境中安装可选依赖，然后填写 Harness、数据集、Judge、记忆抽取模型和 Embedding 配置。

```bash
python -m pip install -e '.[deepseek-harness,mem0-mcp]'
dir=examples/mem0-deepseek-harness
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
vi "$dir/.env"
memory-bench experiment --config "$dir/experiment.yaml"
```

`LLM_BASE_URL` 和 `EMBEDDING_BASE_URL` 必须能从容器访问。宿主机上的 `127.0.0.1` 在容器内指向容器本身。已有 Mem0 服务可直接使用[已有服务入口](existing-services.md#harness-与-fastmcp)。

Harness 通过标准输入输出启动 FastMCP，按 Mem0 服务的 OpenAPI 描述提供工具，无需另启 MCP 端口或注册 Mem0 Platform。写入时仅开放 `add_memories`，转发前校验历史原文并限制单次写入。QA 仅开放 `search_memories`，可多次检索。用户身份由运行和样本确定，召回条数由服务决定。可在Agent 步骤结果的 `structured_output.raw.raw.memory_receipt` 查看工具回执，在 `reports/token_summary.md` 查看消耗。

以下各节为 OpenClaw 示例。Harness 用户可直接[查看结果与清理](#查看结果与清理)。

## backend_direct：部署记忆 API 和回答 Gateway

Workload 负责写入与检索，OpenClaw 负责回答。各示例的 `DIRECT_GATEWAY_TOKEN` 请填写本次部署使用的随机令牌。

直连评测由各记忆系统的适配器确定召回条数或预算。如需调整，在对应示例的 `.env` 中设置 OpenViking 的 `OPENVIKING_RECALL_LIMIT`、JiuwenMemory 的 `JIUWENMEMORY_TOP_K` 或 MemOS 的 `MEMOS_TOP_K`。Hindsight 使用 `HINDSIGHT_RECALL_BUDGET` 和 `HINDSIGHT_RECALL_MAX_TOKENS`，oGMemory 使用 `OGMEM_COMPOSE_TOKEN_BUDGET` 控制上下文预算。Mem0 示例沿用 HTTP 服务与 SDK 的默认行为。

本轮直连召回配置可在运行目录的 `run.json` 中查看，字段为 `config.memory_recall_config`。值为 `null` 表示该环境变量未设置，适配器使用其默认路径。一键实验将这些配置纳入对比指纹。

### oGMemory · backend_direct

填写 `OPENGAUSS_IMAGE`、`DB_PASSWORD`、`OGMEM_API_KEY`，openGauss 镜像须已在本机准备好并支持向量扩展。填写 `EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_API_KEY`、`EMBEDDING_DIMENSION`，维度须与模型实际输出一致。

在同一个 Bash 终端执行准备命令，再任选一种镜像准备方式。

```bash
dir=examples/ogmemory-openclaw
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
docker compose version
export OPENCLAW_IMAGE="${OPENCLAW_IMAGE:-ghcr.io/openclaw/openclaw:2026.6.9}"
docker pull "$OPENCLAW_IMAGE"
```

**方式一：使用现成镜像**

本机已有镜像时直接使用，否则先拉取。

```bash
(
set -eu
image="swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/ogmemory:20261117"
docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image"
python - "$dir/.env" "$image" <<'PYTHON'
import sys
from dotenv import set_key

set_key(sys.argv[1], "MEMORY_IMAGE", sys.argv[2])
PYTHON
)
```

**方式二：从源码构建镜像**

```bash
(
  set -eu
  mkdir -p vendor
  src=$(mktemp -d "$PWD/vendor/ogmemory-master-XXXXXXXX")
  git clone --depth 1 --single-branch --branch master https://gitcode.com/opengauss/oGMemory.git "$src"
  revision=$(git -C "$src" rev-parse HEAD)
  image="workload-ogmemory:master-$revision"
  docker build --label "org.opencontainers.image.revision=$revision" \
    -t "$image" -f "$src/docker/Dockerfile.compose" "$src"
  python - "$dir/.env" "$image" <<'PYTHON'
import sys
from dotenv import set_key

env_file, image = sys.argv[1:]
set_key(env_file, "MEMORY_IMAGE", image)
PYTHON
  printf 'oGMemory master commit %s\n' "$revision"
)
```

**运行评测**

```bash
unset MEMORY_IMAGE
vi "$dir/.env"
memory-bench experiment --config "$dir/experiment-direct.yaml"
```

### OpenViking · backend_direct

填写 `MEMORY_API_KEY`、`MEMORY_ACCOUNT_ID`、`MEMORY_USER_ID`。填写 `EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_API_KEY`、`EMBEDDING_DIMENSION`，维度须与模型实际输出一致。 首次使用时先选择显示语言。英文界面可用 `ov language en`。

```bash
(
set -eu
dir=examples/openviking-openclaw
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
docker compose version
export OPENCLAW_IMAGE="${OPENCLAW_IMAGE:-ghcr.io/openclaw/openclaw:2026.6.9}"
docker pull "$OPENCLAW_IMAGE"
export MEMORY_IMAGE=openviking-cn-beijing.cr.volces.com/volcengine/openviking:v0.5.4
docker pull "$MEMORY_IMAGE"
python -m pip install "openviking==0.5.4"
# 首次使用 ov 时设置显示语言。已设置且想沿用时可跳过此行。
ov language zh-CN
ov --help >/dev/null
vi "$dir/.env"
memory-bench experiment --config "$dir/experiment-direct.yaml"
)
```

### Mem0 · backend_direct

填写 `EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_API_KEY`、`EMBEDDING_DIMENSION`，维度须与模型实际输出一致。
`EMBEDDING_DIMENSION` 用于 Qdrant 存储，Embedding 请求默认使用模型原生维度。 保留 `MEM0_HTTP_PROFILE=benchmark`。构建使用 Mem0 官方 Benchmark HTTP 服务源码和 PyPI 发布的 `mem0ai==2.2.1`。

<a id="mem0-images"></a>

OpenClaw 和 DeepSeek Harness 共用 Mem0 镜像准备命令，各自使用独立的直连配置。

- OpenClaw 直连沿用 Mem0 的默认抽取上限和 Qdrant 默认线程配置。DeepSeek Harness 的 [Mem0 模板](mem0-deepseek-harness/configs/mem0-direct.yaml) 将记忆抽取的 `llm.config.max_tokens` 设为 `8192`。若写入返回 HTTP 200 但记忆数为 0，请检查 Mem0 日志中的 `Error parsing extraction response` 和模型输出上限。
- Harness 示例将 Qdrant 服务线程和搜索线程各设为 `4`，避免高核数主机启动过多线程。可在 `mem0-deepseek-harness/.env` 调整 `MEM0_QDRANT_MAX_WORKERS` 和 `MEM0_QDRANT_MAX_SEARCH_THREADS`。跨 Agent 对比时，请先对齐记忆抽取预算和线程配置。

```bash
(
set -eu
docker pull python:3.11-slim-bookworm
mkdir -p vendor
test -d vendor/mem0-benchmarks/.git || git clone https://github.com/mem0ai/memory-benchmarks.git vendor/mem0-benchmarks
git -C vendor/mem0-benchmarks checkout --detach 4b61c5d31b9c668a12b4f5e78064248a02c82d2b
export DIRECT_MEMORY_IMAGE=workload-mem0-http:4b61c5d-mem0ai2.2.1
(
  set -eu
  build_dir=$(mktemp -d)
  trap 'rm -rf -- "$build_dir"' EXIT
  git -C vendor/mem0-benchmarks archive HEAD:docker/mem0 | tar -x -C "$build_dir"
  sed -i 's|^mem0ai @ git+https://github.com/mem0ai/mem0.git@feat/v3-pipeline$|mem0ai==2.2.1|' "$build_dir/requirements.txt"
  grep -Fxq 'mem0ai==2.2.1' "$build_dir/requirements.txt"
  docker build -t "$DIRECT_MEMORY_IMAGE" "$build_dir"
)
docker pull qdrant/qdrant:v1.15.3
)
```

Harness 用户请返回 [Mem0 OSS 直连](#mem0-oss-直连)或 [Mem0 与 FastMCP](#mem0-与-fastmcp)。OpenClaw 用户继续执行以下命令。

```bash
(
set -eu
dir=examples/mem0-openclaw
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
docker compose version
export OPENCLAW_IMAGE="${OPENCLAW_IMAGE:-ghcr.io/openclaw/openclaw:2026.6.9}"
docker pull "$OPENCLAW_IMAGE"
vi "$dir/.env"
memory-bench experiment --config "$dir/experiment-direct.yaml"
)
```

### MemOS · backend_direct

本示例使用 MemOS 官方 `v2.0.36` tag（提交 `3a16e5fe`）构建自部署 HTTP 服务。

填写 `EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_API_KEY`、`EMBEDDING_DIMENSION`，维度须与模型实际输出一致。另填 `NEO4J_PASSWORD`。
新样本首次写入若未返回记忆 ID，报告会标记写入未确认。

此示例的 MemOS 会在 Embedding 请求里尝试传入 `dimensions`。填好 `.env` 后，下方命令会先预检 Embedding 接口，通过后再启动评测。预检成功表示接口接受该参数，且返回的向量长度与 `EMBEDDING_DIMENSION` 一致。

如果返回 HTTP 400，请按供应商的说明确认是否拒绝该参数。MemOS 只会对它能识别的「不支持 dimensions」错误去掉参数重试。此时还需通过一次实际记忆写入确认回退有效、默认向量长度匹配。其他 HTTP 400 错误需要按上游原因处理。

```bash
(
set -eu
dir=examples/memos-openclaw
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
docker compose version
export OPENCLAW_IMAGE="${OPENCLAW_IMAGE:-ghcr.io/openclaw/openclaw:2026.6.9}"
docker pull "$OPENCLAW_IMAGE"
docker pull python:3.11-slim-bookworm
mkdir -p vendor
test -d vendor/MemOS/.git || git clone https://github.com/MemTensor/MemOS.git vendor/MemOS
memos_tag=v2.0.36
git -C vendor/MemOS fetch origin "refs/tags/$memos_tag:refs/tags/$memos_tag"
git -C vendor/MemOS checkout --detach "refs/tags/$memos_tag"
test "$(git -C vendor/MemOS rev-parse HEAD)" = 3a16e5fe3048a209f722806f4123fa2e533588fd
base_image="workload-memos-base:$memos_tag"
export DIRECT_MEMORY_IMAGE="workload-memos-http:$memos_tag"
docker build -t "$base_image" -f vendor/MemOS/docker/Dockerfile vendor/MemOS
docker build --build-arg MEMOS_BASE="$base_image" -t "$DIRECT_MEMORY_IMAGE" \
  -f "$dir/Dockerfile.direct" "$dir"
docker pull neo4j:5.26.6
docker pull qdrant/qdrant:v1.15.3
vi "$dir/.env"
python - <<'PY'
import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from dotenv import dotenv_values

cfg = {**dotenv_values("examples/memos-openclaw/.env", interpolate=False), **os.environ}
dim = int(cfg["EMBEDDING_DIMENSION"])
request = Request(
    cfg["EMBEDDING_BASE_URL"].rstrip("/") + "/embeddings",
    data=json.dumps({
        "model": cfg["EMBEDDING_MODEL"],
        "input": ["embedding preflight"],
        "dimensions": dim,
    }).encode(),
    headers={"Content-Type": "application/json",
             "Authorization": "Bearer " + cfg["EMBEDDING_API_KEY"]},
)
try:
    with urlopen(request, timeout=20) as response:
        size = len(json.load(response)["data"][0]["embedding"])
except HTTPError as exc:
    raise SystemExit(f"Embedding 预检失败（HTTP {exc.code}）") from None
except (URLError, TimeoutError, ValueError, KeyError, IndexError, TypeError):
    raise SystemExit("Embedding 预检失败，请检查连接或响应格式") from None
if size != dim:
    raise SystemExit(f"Embedding 维度不匹配：期望 {dim}，实际 {size}")
print(f"Embedding 预检通过：{size} 维")
PY

memory-bench experiment --config "$dir/experiment-direct.yaml"
)
```

这组命令会在本次评测中使用刚构建的 `workload-memos-http:v2.0.36`。如果之后单独运行评测，请把同一镜像名写入 `$dir/.env` 的 `DIRECT_MEMORY_IMAGE`。

### JiuwenMemory · backend_direct

通过 `LLM_BASE_URL`、`EMBEDDING_BASE_URL` 设置模型服务地址，默认请求经过容器内的 Token 代理。同一容器内的默认代理地址在直连和插件模式中一致。需要为 JiuwenMemory 指定独立接口时，可设置 `JIUWEN_LLM_BASE_URL`、`JIUWEN_EMBEDDER_BASE_URL`。直接填模型服务地址时，该模型的请求绕过代理，Workload 无法采集其 Token。

填写 `MEMORY_LLM_MODEL` 和随机生成的 `MEMORY_API_KEY`，Workload 用同一个密钥访问 JiuwenMemory HTTP API。填写 `EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_API_KEY`、`EMBEDDING_DIMENSION`，维度须与模型实际输出一致。 如需保留原生抽取提示词，设 `JIUWEN_SOURCE_ID_GUIDANCE=false`。

```bash
(
set -eu
dir=examples/jiuwenmemory-openclaw
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
docker compose version
export OPENCLAW_IMAGE="${OPENCLAW_IMAGE:-ghcr.io/openclaw/openclaw:2026.6.9}"
docker pull "$OPENCLAW_IMAGE"
test -d agent-memory/.git || git clone --quiet --depth 1 --branch v0.2.1 https://github.com/openJiuwen-ai/agent-memory.git
test "$(git -C agent-memory rev-parse HEAD)" = "$(git -C agent-memory rev-parse v0.2.1^{commit})"
export MEMORY_IMAGE=workload-jiuwen-mcp:v0.2.1
cat >Dockerfile.mcp <<'DOCKERFILE'
FROM python:3.11-slim-bookworm
WORKDIR /app
COPY . .
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN python -m pip install --timeout 120 --retries 5 ".[mcp,security]"
CMD ["python", "-m", "jiuwen_memory_entry.mcp_server", "/config/config.yml"]
DOCKERFILE
docker build --build-arg PIP_INDEX_URL="${PIP_INDEX_URL:-https://pypi.org/simple}" \
  -t "$MEMORY_IMAGE" -f Dockerfile.mcp agent-memory
vi "$dir/.env"
memory-bench experiment --config "$dir/experiment-direct.yaml"
)
```

### Hindsight · backend_direct

确认 `HINDSIGHT_API_LLM_PROVIDER` 与所填聊天模型接口兼容。

```bash
(
set -eu
dir=examples/hindsight-openclaw
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
docker compose version
export OPENCLAW_IMAGE="${OPENCLAW_IMAGE:-ghcr.io/openclaw/openclaw:2026.6.9}"
docker pull "$OPENCLAW_IMAGE"
docker pull ghcr.io/vectorize-io/hindsight:1.2.1
docker pull python:3.11-slim-bookworm
vi "$dir/.env"
memory-bench experiment --config "$dir/experiment-direct.yaml"
)
```

## agent_plugin：部署带记忆插件的专用 OpenClaw

历史写入和 QA 召回都经过插件。所选系统的准备和启动命令如下。

### oGMemory · agent_plugin

一键部署的专用 Gateway 仅使用默认 Agent `main`，请保留 OpenClaw 的 `runtime.agent_id: main`。并发测试通过独立的 Gateway、账号和用户隔离样本，无需配置多个 Agent。

填写 `OPENGAUSS_IMAGE`、`DB_PASSWORD`、`OGMEM_API_KEY`，openGauss 镜像须已在本机准备好并支持向量扩展。填写 `EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_API_KEY`、`EMBEDDING_DIMENSION`，维度须与模型实际输出一致。

在同一个 Bash 终端执行准备命令，再任选一种镜像准备方式。

```bash
dir=examples/ogmemory-openclaw
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
docker compose version
export OPENCLAW_IMAGE="${OPENCLAW_IMAGE:-ghcr.io/openclaw/openclaw:2026.6.9}"
docker pull "$OPENCLAW_IMAGE"
```

**方式一：使用现成镜像**

本机已有镜像时直接使用，否则先拉取。

使用现成镜像时，还需在下方编辑 `.env` 的步骤中设置 `PLUGIN_PATH`，指向与该镜像兼容的官方插件目录。优先使用构建该镜像时对应源码中的 `plugins/openclaw`。

```bash
(
set -eu
image="swr.cn-north-4.myhuaweicloud.com/kunpeng-ai/ogmemory:20261117"
docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image"
python - "$dir/.env" "$image" <<'PYTHON'
import sys
from dotenv import set_key

set_key(sys.argv[1], "MEMORY_IMAGE", sys.argv[2])
PYTHON
)
```

**方式二：从源码构建镜像**

```bash
(
  set -eu
  mkdir -p vendor
  src=$(mktemp -d "$PWD/vendor/ogmemory-master-XXXXXXXX")
  git clone --depth 1 --single-branch --branch master https://gitcode.com/opengauss/oGMemory.git "$src"
  revision=$(git -C "$src" rev-parse HEAD)
  plugin="$src/plugins/openclaw"
  test -f "$plugin/openclaw.plugin.json"
  image="workload-ogmemory:master-$revision"
  docker build --label "org.opencontainers.image.revision=$revision" \
    -t "$image" -f "$src/docker/Dockerfile.compose" "$src"
  python - "$dir/.env" "$image" "$plugin" <<'PYTHON'
import sys
from dotenv import set_key

env_file, image, plugin = sys.argv[1:]
set_key(env_file, "MEMORY_IMAGE", image)
set_key(env_file, "PLUGIN_PATH", plugin)
PYTHON
  printf 'oGMemory master commit %s\n' "$revision"
)
```

**选择运行方式**

准备好镜像和插件后，填写 `.env`，再从下面两种启动方式中选一种。

```bash
unset MEMORY_IMAGE PLUGIN_PATH
vi "$dir/.env"
```

**方法一：一键部署并评测**。结束后自动清理本次创建的容器，不能继续复用该 Gateway。

```bash
memory-bench experiment --config "$dir/experiment.yaml"
```

#### 单独部署并复用 oGMemory Gateway

使用方法二或三且没有现成 Gateway 时，先完成上方 oGMemory 插件的镜像和 `.env` 配置准备，跳过 `experiment`。在仓库根目录执行以下命令。若修改过 `deployment.yaml` 顶层的 `name`，查询和清理时请用实际名称替换 `ogmemory-openclaw-locomo`。

```bash
memory-bench deploy --config examples/ogmemory-openclaw/deployment.yaml
memory-bench deploy status --deployment ogmemory-openclaw-locomo
```

确认 `ready` 为 `true` 后，按[方法二的已有服务指南](existing-services.md#复用专用-gateway)查找容器、端口和运行目录，填写 `examples/existing-services/.env.plugin`。之后可使用该指南的 YAML 命令或[方法三的 Python 命令](README.md#方法三用-python-命令行参数运行评测)。每次评测都会重启 Gateway，请勿同时运行多个评测。

全部评测结束后，在部署时的仓库根目录执行以下命令。它会删除本次部署的容器和数据卷，保留 `runs/` 中的报告。

```bash
memory-bench undeploy --deployment ogmemory-openclaw-locomo
```

### OpenViking · agent_plugin

填写 `MEMORY_API_KEY`、`MEMORY_ACCOUNT_ID`、`MEMORY_USER_ID`。填写 `EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_API_KEY`、`EMBEDDING_DIMENSION`，维度须与模型实际输出一致。

```bash
(
set -eu
dir=examples/openviking-openclaw
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
docker compose version
export OPENCLAW_IMAGE="${OPENCLAW_IMAGE:-ghcr.io/openclaw/openclaw:2026.6.9}"
docker pull "$OPENCLAW_IMAGE"
export MEMORY_IMAGE=openviking-cn-beijing.cr.volces.com/volcengine/openviking:v0.5.4
docker pull "$MEMORY_IMAGE"
npm install --prefix "$PWD/vendor" --install-strategy=nested --omit=dev --no-audit --no-fund \
  @openviking/openclaw-plugin@2026.5.8
export PLUGIN_PATH="$PWD/vendor/node_modules/@openviking/openclaw-plugin"
test -f "$PLUGIN_PATH/openclaw.plugin.json"
vi "$dir/.env"
memory-bench experiment --config "$dir/experiment.yaml"
)
```

### Mem0 · agent_plugin

填写 `EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_API_KEY`、`EMBEDDING_DIMENSION`，维度须与模型实际输出一致。另填 pgvector 的 `DB_PASSWORD`。

```bash
(
set -eu
dir=examples/mem0-openclaw
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
docker compose version
export OPENCLAW_IMAGE="${OPENCLAW_IMAGE:-ghcr.io/openclaw/openclaw:2026.6.9}"
docker pull "$OPENCLAW_IMAGE"
docker pull python:3.11-slim-bookworm
docker pull pgvector/pgvector:pg16
mkdir -p vendor
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$PWD/vendor:/install" --entrypoint npm "$OPENCLAW_IMAGE" \
  install --prefix /install --omit=dev --no-audit --no-fund @mem0/openclaw-mem0@1.2.1
export PLUGIN_PATH="$PWD/vendor/node_modules/@mem0/openclaw-mem0"
test -s "$PLUGIN_PATH/dist/index.js"
vi "$dir/.env"
memory-bench experiment --config "$dir/experiment.yaml"
)
```

### MemOS · agent_plugin

当前 Workload 的部署和运行校验固定使用 `@memtensor/memos-local-plugin@2.0.8`。npm 正式版 `2.0.21` 要求 Node.js 22 或更高版本。升级前需同步调整 Workload 的版本校验，并验证插件加载、历史写入和 QA 召回。请使用下方固定版本的安装命令。

QA 阶段由 MemOS 插件自动召回并注入上下文。Agent 可按需调用 `memos_search` 和 `memos_get`，记忆写入保持关闭。

填写 `EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_API_KEY`、`EMBEDDING_DIMENSION`，维度须与模型实际输出一致。

```bash
(
set -eu
dir=examples/memos-openclaw
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
docker compose version
export OPENCLAW_IMAGE="${OPENCLAW_IMAGE:-ghcr.io/openclaw/openclaw:2026.6.9}"
docker pull "$OPENCLAW_IMAGE"
docker pull python:3.11-slim-bookworm
mkdir -p vendor/memos-local
export PLUGIN_PATH="$PWD/vendor/memos-local"
docker run --rm --network host --user "$(id -u):$(id -g)" \
  -e HOME=/tmp -v "$PLUGIN_PATH:/plugin" -w /plugin \
  --entrypoint sh "$OPENCLAW_IMAGE" -ec '
    archive=$(npm pack --silent @memtensor/memos-local-plugin@2.0.8)
    tar -xzf "$archive" --strip-components=1
    rm "$archive"
    npm install --omit=dev --no-audit --no-fund
    node -e "const DB = require(\"better-sqlite3\"); const db = new DB(\":memory:\"); db.close(); console.log(\"SQLite OK\");"
  '
test -f "$PLUGIN_PATH/openclaw.plugin.json"
vi "$dir/.env"
memory-bench experiment --config "$dir/experiment.yaml"
)
```

### JiuwenMemory · agent_plugin

模型服务地址及可选的 JiuwenMemory 专用地址与上面的直连模式配置相同。

填写 `MEMORY_LLM_MODEL`、`MEMORY_API_KEY`。填写 `EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_API_KEY`、`EMBEDDING_DIMENSION`，维度须与模型实际输出一致。 如需保留原生抽取提示词，设 `JIUWEN_SOURCE_ID_GUIDANCE=false`。

```bash
(
set -eu
dir=examples/jiuwenmemory-openclaw
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
docker compose version
export OPENCLAW_IMAGE="${OPENCLAW_IMAGE:-ghcr.io/openclaw/openclaw:2026.6.9}"
docker pull "$OPENCLAW_IMAGE"
test -d agent-memory/.git || git clone --quiet --depth 1 --branch v0.2.1 https://github.com/openJiuwen-ai/agent-memory.git
test "$(git -C agent-memory rev-parse HEAD)" = "$(git -C agent-memory rev-parse v0.2.1^{commit})"
export MEMORY_IMAGE=workload-jiuwen-mcp:v0.2.1
cat >Dockerfile.mcp <<'DOCKERFILE'
FROM python:3.11-slim-bookworm
WORKDIR /app
COPY . .
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN python -m pip install --timeout 120 --retries 5 ".[mcp,security]"
CMD ["python", "-m", "jiuwen_memory_entry.mcp_server", "/config/config.yml"]
DOCKERFILE
docker build --build-arg PIP_INDEX_URL="${PIP_INDEX_URL:-https://pypi.org/simple}" \
  -t "$MEMORY_IMAGE" -f Dockerfile.mcp agent-memory
vi "$dir/.env"
memory-bench experiment --config "$dir/experiment.yaml"
)
```

### Hindsight · agent_plugin

确认 `HINDSIGHT_API_LLM_PROVIDER` 与所填聊天模型接口兼容。

```bash
(
set -eu
dir=examples/hindsight-openclaw
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
docker compose version
export OPENCLAW_IMAGE="${OPENCLAW_IMAGE:-ghcr.io/openclaw/openclaw:2026.6.9}"
docker pull "$OPENCLAW_IMAGE"
docker pull ghcr.io/vectorize-io/hindsight:1.2.1
docker pull python:3.11-slim-bookworm
mkdir -p vendor/hindsight-openclaw
export PLUGIN_PATH="$PWD/vendor/hindsight-openclaw"
docker run --rm --network host --user "$(id -u):$(id -g)" \
  -e HOME=/tmp -v "$PLUGIN_PATH:/plugin" -w /plugin node:24-trixie-slim sh -ec '
    archive=$(npm pack --silent @vectorize-io/hindsight-openclaw@1.2.0)
    tar -xzf "$archive" --strip-components=1
    rm "$archive"
    npm install --omit=dev --ignore-scripts --legacy-peer-deps
  '
test -f "$PLUGIN_PATH/openclaw.plugin.json"
vi "$dir/.env"
memory-bench experiment --config "$dir/experiment.yaml"
)
```

## 查看结果与清理

六种后端的部署示例均已开启 `cleanup_owned_deployment`。评测完成或报错退出时，Workload 会尝试删除本次实验创建的容器、Compose 网络、数据卷和部署运行目录。Docker 镜像以及 `runs/` 下的评测报告和已归档日志会保留。

如果主机断电或进程被强制终止，且本次部署仍有残留，请回到执行 `experiment` 的工作目录，输入本次部署 YAML 顶层的 `name` 清理：

```bash
read -rp "本次部署名称: " deployment
memory-bench undeploy --deployment "$deployment"
```

运行完成后，先[检查评测有效性](README.md#检查评测有效性)，再打开 `reports/run_report.html`。即使命令退出码为 0，也可能有历史写入或压缩失败。

```bash
find runs -path '*/reports/summary.json'
```

BEAM 的 `benchmark_score` 是按类别计算的宏平均分。需要分类明细时，将下方路径设为本次运行目录。

```bash
read -rp "本次运行目录: " run_dir
memory-bench score-run --benchmark beam --run-dir "$run_dir"
```

分类得分在 `reports/beam_scores.json`，同时核对已评分题数和总题数。[BEAM 评分说明](../docs/beam.md)

并发和 Docker 子网可在部署 YAML 中设置。[部署配置说明](../docs/deployment-yaml.md)

### 查看插件 QA 的回执验证

`reports/case_results.json` 的 `qa_memory_verification` 标注该题的插件证据。
`verified` 表示回执已确认，`unverified` 表示回执缺失或无法关联，
`violation` 表示已确认违反评测条件。
Harness 的 `verified` 表示插件成功发起检索并收到有效响应，结果可能为空。每个回合的时延包含进程冷启动。写入和答题的 Token 分别计入 `agent_ingest` 和 `agent_qa`。详见[回执与用量说明](existing-services.md#查看插件-qa-的回执验证)。

使用 OpenClaw 时，Mem0 在本题日志窗口产生多条无法关联的回执时，正常回答仍可评分。
MemOS 的 QA 仅允许 `memos_search` 和 `memos_get`。若回执记录到成功执行其他 Agent 工具，该题标记为 `violation`，评分只用于诊断。

在 `reports/summary.json` 的 `resource_summary.evaluation.qa_memory_verification`
中查看已评分题的准确率（`answered`）、通过记忆路径验证的题目准确率（`verified`）
和回执验证覆盖率（`verified_coverage`）。存在未验证或违规题时，整轮
`benchmark_score` 为空，`raw_benchmark_score` 保留本轮已评分题的结果。
Agent 请求失败、明确的后端失败或无法完成安全收尾时，仍按运行失败处理。

## 结果示例：准确率和 Token 消耗

下面是 oGMemory 的一次 LoCoMo 单题实测（`backend_direct`）。打开本次运行目录下的 `reports/summary.json` 看评分，打开 `reports/token_summary.md` 看用量。

| 指标 | 本次结果 | 怎么读 |
|---|---|---|
| 准确率 | **100%（1/1）** | `benchmark_score=1.0`，本次只测了 1 道题。 |
| 评分覆盖率与有效性 | **100%，有效** | `evaluation_coverage=1.0` 表示所有应评分题目都已评分，`run_validity.valid=true` 表示通过运行检查。正式分数为空时，先查 `run_validity.reasons`。 |
| 已观测系统 LLM Token | **29,926** | 记忆侧 LLM 19,983，Agent 回答 9,943。对应 `token_summary.json` 的 `observed_system_llm_tokens`。 |

**比较用量时先看采集范围。** Judge 用量排除在系统统计之外，Embedding 单列。本例的 `complete_system_llm_tokens=null` 表示无法确认完整消耗；未观测的调用不能按 0 计算。比较两次结果时，应使用相同题集，并核对两份 Token 报告覆盖的调用阶段。
