# DeepSeek Harness

The `deepseek-harness` process agent handles one text turn per invocation.
Use the [existing-service example](../../../../examples/existing-services.md#deepseek-harness) for oGMemory and Mem0 in `backend_direct` mode. In `agent_plugin` mode, oGMemory uses an official Cordis plugin and Mem0 uses FastMCP to expose phase-specific tools from the Mem0 REST service.

The SDK receives the benchmark system prompt and the user message in separate fields.
Each invocation uses a temporary workspace and Harness home. The `sdk-minimal` patch disables shell
and file tools and the working-directory tool. Check the patch against the runtime before
upgrading the SDK. The adapter reports the model, SDK version, finish reason and available assistant
token counts. Failed or truncated turns never supply an answer to the Judge.
