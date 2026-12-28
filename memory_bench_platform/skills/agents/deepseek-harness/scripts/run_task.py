"""One isolated DeepSeek Harness session per history or QA turn."""
import json
import os
import sys
import tempfile
from importlib import import_module
from pathlib import Path

from memory_bench_platform.loader import agent_qa_settings
from memory_bench_platform.paths import SKILLS_ROOT

runtime = import_module("skills.agents.deepseek-harness.scripts.harness_runtime")


def answer(request):
    messages = request.get("messages", [])
    if (request.get("attachments") or len(messages) != 1 or messages[0].get("role") != "user"
            or not messages[0].get("content", "").strip()):
        raise runtime.ConfigurationError("Expected a single text message without attachments")
    if not os.getenv("DEEPSEEK_API_KEY", "").strip():
        raise runtime.ConfigurationError("DEEPSEEK_API_KEY is required")

    agent, sdk_version = runtime.harness_sdk()
    from deepseek_harness import DeepSeekHarness

    model = agent_qa_settings(SKILLS_ROOT, agent, os.environ)["model_id"]
    patch = SKILLS_ROOT / "agents" / agent.id / agent.runtime["qa"]["patch"]
    with tempfile.TemporaryDirectory(prefix="memory-bench-dsh-") as root:
        workspace = Path(root) / "workspace"
        workspace.mkdir()
        with runtime.native_turn(request, Path(root)) as (patches, env, receipt, capture):
            env["DSH_SYSTEM_PROMPT"] = request.get("system_prompt") or "Answer using the recalled evidence."
            with DeepSeekHarness(
                profile="sdk-minimal", model=model, cwd=str(workspace), runtime_cwd=str(workspace),
                dsh_home=str(Path(root) / "home"), patches=(str(patch), *patches), env=env,
                shutdown_timeout_seconds=315 if capture else 1,
            ) as harness:
                result = harness.run(messages[0]["content"])
                if capture and result.finish_reason == "completed":
                    capture()
    raw = {"model": model, "sdk_version": sdk_version,
           "finish_reason": result.finish_reason}
    usage = [event["data"]["usage"] for event in result.events
             if event.get("type") == "assistant/message" and event["data"].get("usage")]
    if usage and all("inputTokens" in item and "outputTokens" in item for item in usage):
        prompt = sum(item["inputTokens"] for item in usage)
        completion = sum(item["outputTokens"] for item in usage)
        raw["usage"] = {"prompt_tokens": prompt, "completion_tokens": completion,
                        "total_tokens": prompt + completion}
    if receipt:
        raw["memory_receipt"] = receipt
        if receipt["action"] == "ingest" and receipt["status"] != "verified":
            return {"status": "failed", "error_message": "Native memory capture not confirmed",
                    "raw": raw, "exit_code": 1}
    if result.finish_reason != "completed" or not result.final_response.strip():
        return {"status": "failed", "error_message": "Harness did not complete a non-empty answer",
                "raw": raw, "exit_code": 1}
    return {"status": "ok", "agent_answer": result.final_response.strip(), "raw": raw, "exit_code": 0}


def run(request):
    try:
        return answer(request)
    except runtime.ConfigurationError as exc:
        return {"status": "failed", "exit_code": 1, "error_message": str(exc)}
    except ModuleNotFoundError:
        return {"status": "failed", "exit_code": 1,
                "error_message": "Install the deepseek-harness extra with pip install -e '.[deepseek-harness]'"}
    except Exception as exc:
        # SDK diagnostics may contain provider requests and credentials.
        return {"status": "failed", "exit_code": 1,
                "error_message": f"DeepSeek Harness failed ({type(exc).__name__})"}


if __name__ == "__main__":
    json.dump(run(json.load(sys.stdin)), sys.stdout)
