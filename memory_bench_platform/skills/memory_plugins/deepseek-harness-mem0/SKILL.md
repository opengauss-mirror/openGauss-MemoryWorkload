# DeepSeek Harness + Mem0 via FastMCP

Use the [deployment guide](../../../../examples/deploy-and-test.md#mem0-与-fastmcp) or the [existing service guide](../../../../examples/existing-services.md#harness-与-fastmcp). Install the deepseek-harness and mem0-mcp extras on the host.

Each Harness turn starts a FastMCP stdio process from the same Python environment. It reads /openapi.json from MEM0_API_URL with optional MEM0_API_KEY (X-API-Key). Use a trusted local or HTTPS endpoint with synchronous writes and default inference enabled.

Ingestion exposes only add_memories (POST /memories). The adapter checks the exact single user message before forwarding one write. QA exposes only search_memories (POST /search). The transport binds user_id or filters.user_id to the run and sample and leaves search limits to the service. The adapter checks tool call IDs, counts results, requires ADD or UPDATE for ingestion and accepts successful empty searches. Start a fresh run after an uncertain write.
