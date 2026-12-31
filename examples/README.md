# 运行记忆评测

## 先按测试目标选模式

| 你想测什么 | 选择的模式 | 历史如何写入，问题如何回答 |
|---|---|---|
| 在相同的回答条件下，比较不同记忆后端保存和找回信息的效果 | `backend_direct`（后端直连） | Workload 通过适配器把历史写入记忆后端。答题时，Workload 调用后端检索，把问题和召回内容一起交给 OpenClaw 或 DeepSeek Harness 回答。 |
| 了解用户通过 Agent 对话时，记忆集成能否记住历史并帮助答题 | `agent_plugin`（Agent 记忆集成） | 历史和问题都交给 OpenClaw 或 DeepSeek Harness。历史阶段通过插件或记忆工具写入，答题时通过该集成自动召回或调用工具查找记忆。 |

例如，比较 oGMemory 和 OpenViking 的后端效果，选 `backend_direct`；验证 oGMemory 插件能否把上次对话中的事实用于本次回答，选 `agent_plugin`。比较不同系统的得分或 Token 消耗时，使用相同模式、数据集和模型。

## 再选运行方法

| 方法 | 适用场景 | 命令入口 |
|---|---|---|
| 方法一：[一键部署并测试](deploy-and-test.md) | 需要 Workload 通过 Docker Compose 创建服务并执行评测 | `memory-bench experiment --config ...` |
| 方法二：[连接已有服务，按配置文件测试](existing-services.md) | 服务已就绪，用 YAML 保存并复用评测参数 | `memory-bench run --config ...` |
| 方法三：[连接已有服务，按命令行参数测试](#方法三用-python-命令行参数运行评测) | 服务已就绪，直接指定数据集、记忆系统和并发数 | `python -m memory_bench_platform.cli run ...` |

DeepSeek Harness 支持 oGMemory（直连或插件）和 Mem0（OSS 直连或 FastMCP 工具）。配置方式参见[一键部署](deploy-and-test.md#deepseek-harness)或[连接已有服务](existing-services.md#deepseek-harness)。

## 方法三：用 Python 命令行参数运行评测

以 OpenClaw + oGMemory 插件运行 LoCoMo 第一个样本（case0）为例。此方法复用已有服务，连接及评分信息从环境变量读取，无需编写 `experiment.yaml`。

### 前置准备

使用已加载 oGMemory 插件的专用 Gateway 和 `main` Agent。若没有现成服务，请先[单独部署 Gateway](deploy-and-test.md#单独部署并复用-ogmemory-gateway)。方法一结束后会自动清理容器。评测会重启 Gateway，请独占使用。在 Linux 宿主机的仓库根目录用 Bash 执行以下命令。

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e . 'python-dotenv[cli]'
mkdir -p data
curl -fL --retry 3 https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json -o data/locomo10.json
python -c 'import json, sys; json.dump(json.load(sys.stdin)[:1], sys.stdout)' < data/locomo10.json > data/locomo-case0.json

env_file=examples/existing-services/.env.plugin
test -f "$env_file" || install -m 600 "$env_file.example" "$env_file"
```

按[已有服务指南](existing-services.md#复用专用-gateway)查询容器、端口和运行目录。编辑 `examples/existing-services/.env.plugin`，按[模板](existing-services/.env.plugin.example)填写 `OPENCLAW_*`（Gateway 地址、令牌和宿主机路径）、`OGMEM_*`（容器、状态文件和服务连接）及 `LOCOMO_*`（评分模型）。回答模型在 Gateway 中配置。

### 运行命令

```bash
python -m dotenv -f examples/existing-services/.env.plugin run -- \
  python -m memory_bench_platform.cli run \
    --benchmark locomo \
    --agent openclaw \
    --memory-backend ogmemory \
    --memory-integration agent_plugin \
    --data-path data/locomo-case0.json \
    --sample-concurrency 1 \
    --qa-concurrency 4 \
    --qa-per-sample 4 \
    --judge-concurrency 3
```

### 参数说明

| 参数 | 含义 |
|---|---|
| `-f` | 指定本次命令加载的环境变量文件。已导出所需环境变量时，可直接从 `python -m memory_bench_platform.cli run` 开始执行。 |
| `--benchmark` | 评测集标识，如 `locomo`、`longmemeval`、`beam`。切换时同步更换数据文件和评分配置。 |
| `--agent` | 执行任务的 Agent，本例为 `openclaw`。 |
| `--memory-backend` | 记忆系统标识，本例为 `ogmemory`。更换后端时需配置对应的服务和插件。 |
| `--memory-integration` | `agent_plugin` 通过插件评测。使用 `backend_direct` 时请按[直连指南](existing-services.md)准备环境。 |
| `--data-path` | 相对于当前工作目录的数据路径。运行全量 LoCoMo 时改为 `data/locomo10.json`。 |
| `--sample-concurrency` | 同时处理的样本数，默认 `1`。不同样本可并行写入历史、抽取记忆和答题，同一样本内的历史按顺序写入。 |
| `--qa-concurrency` | 同时答题的总数上限。 |
| `--qa-per-sample` | 单个样本同时答题的上限，不能超过总上限。串行答题时将两项均设为 `1`。 |
| `--judge-concurrency` | 同时评分的任务数上限。 |

**如何并行抽取记忆？** case0 只有一个样本，提高样本并发数不会加速。运行全量 LoCoMo 时，`backend_direct` 可直接设置 `--sample-concurrency 2`。本例的 oGMemory 插件使用单个 Gateway，须保持 `1`。如需并行处理多个样本，请用方法一，在 [deployment.yaml](ogmemory-openclaw/deployment.yaml) 的 `combinations[].execution` 下设置 `sample_concurrency: 2`，让每个活跃样本独占一个 Gateway。详见[跨样本并发](../docs/sample-concurrency.md)。

## 检查评测有效性

三种方法都需要检查 `reports/summary.json`。即使命令退出码为 0、QA 已完成，历史写入或压缩失败仍可能导致本轮无效。输入本次包含 `reports/` 的运行目录：

```bash
read -rp "本次运行目录: " run_dir
python - "$run_dir/reports/summary.json" <<'PYTHON'
import json, sys
from pathlib import Path

report = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
validity = report["run_validity"]
print("run_validity.valid =", validity["valid"])
print("evaluation_coverage =", report["evaluation_coverage"])
if validity["valid"] is not True:
    print("run_validity.reasons =", validity.get("reasons", []))
    sys.exit(1)
print("benchmark_score =", report["benchmark_score"])
PYTHON
```

若本轮无效，先查看 `run_validity.reasons`。若检查点未就绪，可在 `records/checkpoint_readiness.json` 中查看 `failed_steps`。有效后再比较[逐题结果和 Token 用量](existing-services.md#查看结果与保留的数据)。
