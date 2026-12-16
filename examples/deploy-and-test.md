# 部署服务并运行记忆评测

Workload 使用 Docker Compose v2 创建测试容器，完成历史写入、QA 和评分，自动清理本次部署。以下命令在 Linux 的 Bash 中执行。

先在 Linux 上完成一次平台安装和数据准备，再从下方两个模式中选择一个，执行所选记忆系统的完整示例。命令均从仓库根目录运行。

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

部署需要 Docker Compose v2 和与主机架构匹配的镜像。以下按 LoCoMo 全量示范。每段都会打开对应系统的 `.env`，填写 `LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY`（容器可访问的回答模型）及 `LOCOMO_BASE_URL`、`LOCOMO_METRIC_MODEL`、`LOCOMO_API_KEY`（评分模型）。切换数据集时按上表更换数据和评分配置。每个示例在新的 Bash 中运行时，先进入仓库并激活 `.venv`；避免沿用其他实验导出的同名变量。

使用代理时，Workload 会把同一 Compose 网络内的服务名和回环地址追加到容器的 `NO_PROXY` / `no_proxy`，并保留环境或服务配置中已有的条目。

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
export OPENCLAW_IMAGE=ghcr.io/openclaw/openclaw:2026.6.9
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
  src=$(mktemp -d "$PWD/vendor/ogmemory-dev-XXXXXXXX")
  git clone --depth 1 --single-branch --branch dev https://gitcode.com/opengauss/oGMemory.git "$src"
  revision=$(git -C "$src" rev-parse HEAD)
  image="workload-ogmemory:dev-$revision"
  docker build --label "org.opencontainers.image.revision=$revision" \
    -t "$image" -f "$src/docker/Dockerfile.compose" "$src"
  python - "$dir/.env" "$image" <<'PYTHON'
import sys
from dotenv import set_key

env_file, image = sys.argv[1:]
set_key(env_file, "MEMORY_IMAGE", image)
PYTHON
  printf 'oGMemory dev commit %s\n' "$revision"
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
export OPENCLAW_IMAGE=ghcr.io/openclaw/openclaw:2026.6.9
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

```bash
(
set -eu
dir=examples/mem0-openclaw
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
docker compose version
export OPENCLAW_IMAGE=ghcr.io/openclaw/openclaw:2026.6.9
docker pull "$OPENCLAW_IMAGE"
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
export OPENCLAW_IMAGE=ghcr.io/openclaw/openclaw:2026.6.9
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
export OPENCLAW_IMAGE=ghcr.io/openclaw/openclaw:2026.6.9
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
export OPENCLAW_IMAGE=ghcr.io/openclaw/openclaw:2026.6.9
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
export OPENCLAW_IMAGE=ghcr.io/openclaw/openclaw:2026.6.9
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
  src=$(mktemp -d "$PWD/vendor/ogmemory-dev-XXXXXXXX")
  git clone --depth 1 --single-branch --branch dev https://gitcode.com/opengauss/oGMemory.git "$src"
  revision=$(git -C "$src" rev-parse HEAD)
  plugin="$src/plugins/openclaw"
  test -f "$plugin/openclaw.plugin.json"
  image="workload-ogmemory:dev-$revision"
  docker build --label "org.opencontainers.image.revision=$revision" \
    -t "$image" -f "$src/docker/Dockerfile.compose" "$src"
  python - "$dir/.env" "$image" "$plugin" <<'PYTHON'
import sys
from dotenv import set_key

env_file, image, plugin = sys.argv[1:]
set_key(env_file, "MEMORY_IMAGE", image)
set_key(env_file, "PLUGIN_PATH", plugin)
PYTHON
  printf 'oGMemory dev commit %s\n' "$revision"
)
```

**运行评测**

```bash
unset MEMORY_IMAGE PLUGIN_PATH
vi "$dir/.env"
memory-bench experiment --config "$dir/experiment.yaml"
```

### OpenViking · agent_plugin

填写 `MEMORY_API_KEY`、`MEMORY_ACCOUNT_ID`、`MEMORY_USER_ID`。填写 `EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_API_KEY`、`EMBEDDING_DIMENSION`，维度须与模型实际输出一致。

```bash
(
set -eu
dir=examples/openviking-openclaw
test -f "$dir/.env" || install -m 600 "$dir/.env.example" "$dir/.env"
docker compose version
export OPENCLAW_IMAGE=ghcr.io/openclaw/openclaw:2026.6.9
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
export OPENCLAW_IMAGE=ghcr.io/openclaw/openclaw:2026.6.9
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
export OPENCLAW_IMAGE=ghcr.io/openclaw/openclaw:2026.6.9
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
export OPENCLAW_IMAGE=ghcr.io/openclaw/openclaw:2026.6.9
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
export OPENCLAW_IMAGE=ghcr.io/openclaw/openclaw:2026.6.9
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

运行完成后，在终端输出的运行目录中打开 `reports/run_report.html`。也可以查看 `reports/summary.json` 中的准确率、评分覆盖率和运行有效性。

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
例如 Mem0 在本题日志窗口产生多条无法关联的回执时，正常回答仍可评分。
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
