"""Lifecycle checks for the per-turn DeepSeek Harness Cordis plugin."""
import json
import os
import sys
from importlib import import_module
from pathlib import Path

from memory_bench_platform.protocol import MemoryPluginTaskOutput

runtime = import_module("skills.agents.deepseek-harness.scripts.harness_runtime")
ConfigurationError = runtime.ConfigurationError


class ReceiptError(ValueError):
    code = "HARNESS_RECEIPT"
    category = "verification"


def execute(request, plugin):
    context = request["runtime_context"]
    action, inputs = request["action"], request["inputs"]
    if (context["memory_integration"] != "agent_plugin" or context["agent_id"] != plugin.agent
            or context["memory_id"] != plugin.memory or context["memory_plugin_id"] != plugin.id):
        raise ConfigurationError("Unexpected Harness plugin binding")
    path = Path(context["run_dir"]) / "records" / "harness-memory.json"
    state = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    phase = state.get("phase")
    scope = state.get("scope_id")
    if action == "finalize":
        state["phase"] = "finished"
    elif phase == "finished":
        raise ValueError("Harness memory lifecycle already finished")
    elif action == "validate":
        if not os.getenv("DEEPSEEK_API_KEY", "").strip():
            raise ConfigurationError("DEEPSEEK_API_KEY is required")
        runtime.harness_sdk()
        runtime.plugin_adapter(plugin).settings(plugin)
        return {}
    elif action == "prepare":
        scope = inputs["scope_id"]
        if not scope.startswith(context["run_id"] + ":") or scope in state.get("episodes", []):
            raise ValueError("Invalid or reused Harness memory scope")
        state = {"phase": "prepared", "scope_id": scope, "episodes": [*state.get("episodes", []), scope]}
    elif not scope or inputs.get("scope_id", scope) != scope:
        raise ValueError("Harness memory scope mismatch")
    elif action == "set_phase":
        target = inputs["phase"]
        if (phase, target) not in {("prepared", "ingest"), ("qa", "ingest"), ("ingest", "qa")}:
            raise ValueError("Invalid Harness memory phase transition")
        state["phase"] = target
    elif action in ("before_agent", "after_agent"):
        agent = inputs["agent_request"]
        meta = agent["metadata"]
        if (meta.get("scope_id") != scope or phase not in ("ingest", "qa")
                or meta.get("purpose") != "memory_" + phase
                or meta.get("memory_plugin_id") != context["memory_plugin_id"]):
            raise ValueError("Harness turn does not match the active scope or phase")
        if action == "before_agent":
            if plugin.capabilities.get("agent_tool_ingest" if phase == "ingest" else "agent_tool_recall"):
                return {"system_prompt_suffix": runtime.plugin_adapter(plugin).instructions(agent, phase)}
            return {}
        if inputs["agent_result"]["status"] != "ok":
            return {}
        receipt = inputs["agent_result"].get("raw", {}).get("memory_receipt")
        if not isinstance(receipt, dict) or not {"action", "task", "scope_id", "package", "status"} <= receipt.keys():
            raise ReceiptError("Incomplete Harness memory receipt")
        expected = "ingest" if phase == "ingest" else "recall"
        if (receipt["action"] != expected or receipt["task"] != agent["task_id"]
                or receipt["scope_id"] != scope or receipt["package"] != plugin.runtime["package"]):
            raise ReceiptError("Missing or mismatched Harness memory receipt")
        if phase == "qa":
            return {"qa_memory_status": receipt["status"], "recall_verification_reason": receipt.get("reason")}
        if receipt["status"] != "verified":
            raise ReceiptError("Native memory write not confirmed")
        return {"captured": True}
    else:
        raise ValueError("Unsupported Harness memory action or phase")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")
    # QA sessions allow only read requests, even after an earlier capture failed.
    return {"phase": state["phase"], "read_only_verified": state["phase"] == "qa"}


def main(entrypoint):
    operation = {}
    try:
        plugin = runtime.load_binding(Path(entrypoint).resolve().parents[1].name)
        request = json.load(sys.stdin)
        operation["action"] = request["action"]
        output = execute(request, plugin)
        result = MemoryPluginTaskOutput(status="ok", state="completed", operation=operation, output=output)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, ImportError) as exc:
        if isinstance(exc, (ConfigurationError, ReceiptError)):
            code, category = exc.code, exc.category
        elif isinstance(exc, OSError):
            code, category = "HARNESS_IO", "runtime"
        elif isinstance(exc, (KeyError, TypeError, AttributeError, ImportError, json.JSONDecodeError)):
            code, category = "HARNESS_INPUT", "configuration"
        else:
            code, category = "HARNESS_PHASE", "lifecycle"
        result = MemoryPluginTaskOutput(
            status="failed", state="failed", operation=operation,
            error={"type": type(exc).__name__, "code": code, "category": category,
                   "retryable": False, "message": str(exc)},
        )
    print(result.model_dump_json())
