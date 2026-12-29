# 运行记忆评测

## 先按测试目标选模式

| 你想测什么 | 选择的模式 | 历史如何写入，问题如何回答 |
|---|---|---|
| 在相同的回答条件下，比较不同记忆后端保存和找回信息的效果 | `backend_direct`（后端直连） | Workload 通过适配器把历史写入记忆后端。答题时，Workload 调用后端检索，把问题和召回内容一起交给 OpenClaw 或 DeepSeek Harness 回答。 |
| 了解用户通过 Agent 对话时，记忆集成能否记住历史并帮助答题 | `agent_plugin`（Agent 记忆集成） | 历史和问题都交给 OpenClaw 或 DeepSeek Harness。历史阶段通过插件或记忆工具写入，答题时通过该集成自动召回或调用工具查找记忆。 |

例如，比较 oGMemory 和 OpenViking 的后端效果，选 `backend_direct`；验证 oGMemory 插件能否把上次对话中的事实用于本次回答，选 `agent_plugin`。比较不同系统的得分或 Token 消耗时，使用相同模式、数据集和模型。

## 再按服务是否已部署选指南

| 你的环境 | 操作指南 |
|---|---|
| DeepSeek Harness 连接已有 oGMemory（直连或插件）或 Mem0（OSS 直连或 FastMCP 工具） | [使用已有服务](existing-services.md#deepseek-harness) |
| DeepSeek Harness 一键部署 oGMemory（直连或插件）或 Mem0（OSS 直连或 FastMCP 工具） | [部署服务并测试](deploy-and-test.md#deepseek-harness) |
| 已有记忆系统和 OpenClaw Gateway | [连接已有服务并测试](existing-services.md) |
| 使用 OpenClaw，需用 Docker Compose 创建服务并测试 | [部署服务并测试](deploy-and-test.md) |

各指南均说明 `backend_direct` 和 `agent_plugin` 的配置、启动命令和结果位置。
