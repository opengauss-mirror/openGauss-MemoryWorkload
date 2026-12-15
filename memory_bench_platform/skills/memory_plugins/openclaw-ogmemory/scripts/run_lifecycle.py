"""memory-plugin/1 lifecycle using native oGMemory compact and recall."""
from __future__ import annotations
import argparse
import hashlib
import json
import math
import os
import re
from pathlib import Path
import shutil
import secrets
import subprocess
import sys
import time
import urllib.parse
import urllib.error
import urllib.request

# Lifecycle scripts also run directly from a checkout without installing Workload.
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "agents/openclaw/scripts"))
import gateway_recovery

PLUGIN = "og-memory-context-engine"
CONTAINER_ENV = "OGMEM_GATEWAY_CONTAINER"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def save(path, state):
    temp = path.with_suffix(".tmp")
    with open(temp, "w", opener=lambda name, flags: os.open(name, flags, 0o600)) as out:
        os.chmod(temp, 0o600)
        json.dump(state, out, indent=2)
    temp.replace(path)


def prepare_runtime(source_config, upstream, destination, api_url, runtime_path=None, gateway_port=None):
    """Copy an unmodified native plugin into an isolated, initially inactive runtime."""
    config = json.loads(source_config.read_text())
    schema = json.loads((upstream / "openclaw.plugin.json").read_text())
    props = schema.get("configSchema", {}).get("properties", {})
    if schema.get("id") != PLUGIN or any(props.get(k, {}).get("type") != "boolean"
                                        for k in ("autoCapture", "autoRecall")):
        raise ValueError("Native oGMemory plugin with autoCapture/autoRecall is required")
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    runtime = Path(runtime_path) if runtime_path else destination.resolve()
    shutil.copytree(upstream, destination / "plugin",
                    ignore=shutil.ignore_patterns("node_modules", ".git", "__pycache__"))
    entry = {"mode": "remote", "memoryApiBaseUrl": api_url,
             "autoCapture": False, "autoRecall": False,
             "compactTakeoverEnabled": True, "shortTermIndexMode": "async",
             "prefetchEnabled": False, "toolResultExternalizationEnabled": False,
             "toolResultFirstViewExternalizationEnabled": False, "traceCaptureContent": False}
    if os.environ.get("OGMEM_API_KEY"):
        entry["authApiKey"] = os.environ["OGMEM_API_KEY"]
    defaults = config.get("agents", {}).get("defaults", {})
    output = {"models": config.get("models", {}),
        "agents": {"defaults": {"model": defaults.get("model", {}),
            "workspace": str(runtime / "workspace"), "skipBootstrap": True,
            "memorySearch": {"enabled": False}, "heartbeat": {"every": "0m"}, "timeoutSeconds": 900}},
        "tools": {"deny": ["*"]},
        "plugins": {"enabled": True, "allow": [PLUGIN],
            "load": {"paths": [str(runtime / "plugin")]},
            "slots": {"memory": "none", "contextEngine": PLUGIN},
            "entries": {PLUGIN: {"enabled": True, "config": entry}}},
        "gateway": {"mode": "local"}}
    if gateway_port is not None:
        if not 1 <= gateway_port <= 65535:
            raise ValueError("gateway_port must be between 1 and 65535")
        output["gateway"].update(port=gateway_port, bind="loopback",
            auth={"mode": "token", "token": secrets.token_hex(24)},
            reload={"mode": "off"},
            http={"endpoints": {"responses": {"enabled": True}}})
    target = destination / "openclaw.json"
    save(target, output)
    save(destination / "phase.json", {"active": False})
    save(destination / "provenance.json", {
        "upstream_plugin_sha256": hashlib.sha256((upstream / "index.js").read_bytes()).hexdigest(),
        "upstream_schema_sha256": hashlib.sha256((upstream / "openclaw.plugin.json").read_bytes()).hexdigest(),
        "phase_control": "native_autoCapture_autoRecall",
        "extraction_trigger": "agent_native_compact"})
    return target


def backend(base, path, body, identity, *, method="POST", timeout=60):
    headers = {"Content-Type": "application/json", "X-Account-ID": identity["accountId"],
               "X-User-ID": identity["userId"], "X-Agent-ID": identity["agentId"]}
    if os.environ.get("OGMEM_API_KEY"):
        headers["X-API-Key"] = os.environ["OGMEM_API_KEY"]
    url = base.rstrip("/") + path
    data = None
    if method == "GET":
        url += "?" + urllib.parse.urlencode(identity)
    else:
        data = json.dumps({**body, **identity}).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers,
                                                      method=method), timeout=timeout) as response:
        result = json.load(response)
    if not isinstance(result, dict) or result.get("ok") is False or result.get("error"):
        raise RuntimeError("oGMemory rejected readiness request")
    return result


def configure(path, config, state, phase, *, verify_native=False):
    config["agents"]["defaults"]["heartbeat"] = {"every": "0m"}
    entry = config["plugins"]["entries"][PLUGIN]["config"]
    entry.update(state.get("identity", {}))
    if state.get("identity"):
        entry["authAccountId"] = state["identity"]["accountId"]
    entry.update(autoCapture=phase == "ingest", autoRecall=phase == "qa",
                 compactTakeoverEnabled=True, shortTermIndexMode="async")
    save(path.with_name("openclaw.json"), config)
    # Mark the new state usable only after the dedicated Gateway has loaded it.
    save(path, {**state, "phase": phase, "gateway_ready": False})
    if os.environ.get("OPENCLAW_TRANSPORT") == "http":
        gateway_recovery.restart_dedicated_gateway(
            path.parent, CONTAINER_ENV, config, expected_plugin=PLUGIN if verify_native else None)
        save(path, {**state, "phase": phase, "gateway_ready": True,
                    "config_sha256": hashlib.sha256(path.with_name("openclaw.json").read_bytes()).hexdigest()})


def gateway_container(path):
    return gateway_recovery.dedicated_container(path.parent, CONTAINER_ENV)


class SettledHistoryFailure(RuntimeError):
    """A failed write with no pending work; QA still needs a verified phase switch."""


def idle_after_failure(base, state, sid):
    receipt = backend(base, "/api/v1/call/wait_until_idle",
                      {"sessionId": sid, "timeoutSeconds": 5, "drainOutbox": False, "waitOutbox": True},
                      state["identity"], timeout=10)
    outbox = receipt.get("outbox") or {}
    return (receipt.get("idle") is True and not outbox.get("error")
            and outbox.get("supported") is not False and outbox.get("total") == 0)


def confirmed_prepare_failure(text):
    marker = "[og-memory] HTTP 500 from prepare_compaction, body: "
    bodies = [line.split(marker, 1)[1] for line in text.splitlines()
              if marker in line]
    if len(bodies) != 1:
        return False
    try:
        receipt = json.loads(bodies[0])
    except ValueError:
        return False
    return isinstance(receipt, dict) and (receipt.get("request_status"), receipt.get("retry_action")) == ("FAILED", "manual_review")


def recover_quarantined_compact(path, state, sid, logs):
    # A quarantined engine can even produce a successful legacy compact reply.
    # The dedicated Gateway runs only one history commit at a time.
    if ("[og-memory] HTTP compact error: TimeoutError" in logs and
            gateway_recovery.engine_quarantined(logs, PLUGIN, "compact")):
        config = json.loads(path.with_name("openclaw.json").read_text())
        base = config["plugins"]["entries"][PLUGIN]["config"]["memoryApiBaseUrl"]
        archive_status = "unconfirmed"
        try:
            context = backend(base, "/api/v1/sessions/" + urllib.parse.quote(sid, safe="") + "/context",
                              {}, state["identity"], method="GET", timeout=5)
            if context.get("session_id") == sid and any(
                isinstance(row, dict) and row.get("archive_id") for row in (context.get("archives") or [])
            ):
                archive_status = "observed"
        except (OSError, RuntimeError, ValueError):
            pass  # A missing read receipt must not prevent Gateway recovery.
        configure(path, config, state, "ingest", verify_native=True)
        raise RuntimeError(f"Native compact timed out; archive={archive_status}; "
                           "dedicated Gateway recovered; compact was not resubmitted")


def native_compact(container, key):
    proc = subprocess.run(["docker", "exec", container, "openclaw",
        "gateway", "call", "sessions.compact", "--params", json.dumps({"key": key}),
        "--json", "--timeout", "600000"], check=True, capture_output=True,
        text=True, timeout=630)
    text = proc.stdout.strip()
    try:
        result = json.loads(text)
    except json.JSONDecodeError:
        result = json.loads(text[text.find("{"):text.rfind("}") + 1])
    return result


def commit(path, state, inputs):
    """Invoke the native context engine on the actual Gateway transcript."""
    if state.get("phase") != "ingest" or inputs.get("scope_id") != state["scope_id"]:
        raise ValueError("Compact requires the active ingest scope")
    if os.environ.get("OPENCLAW_TRANSPORT") != "http":
        raise ValueError("Native compact requires the dedicated HTTP Gateway")
    if not state.get("gateway_ready") or state.get("config_sha256") != hashlib.sha256(path.with_name("openclaw.json").read_bytes()).hexdigest():
        raise ValueError("oGMemory Gateway has not loaded the active config")
    handle = inputs.get("session_handle") or {}
    sid, key = handle.get("session_id"), handle.get("gateway_session_key")
    if not sid or not key:
        raise ValueError("Compact requires the actual Gateway session ID and key")
    # Run the CLI inside the owned container, using its existing config/auth.
    container = gateway_container(path)
    started = str(time.time())
    try:
        result = native_compact(container, key)
    except (subprocess.SubprocessError, ValueError):
        recover_quarantined_compact(path, state, sid, gateway_recovery.operation_logs(container, started))
        raise
    logs = gateway_recovery.operation_logs(container, started)
    recover_quarantined_compact(path, state, sid, logs)
    if not isinstance(result, dict) or result.get("ok") is not True or result.get("compacted") is not True:
        if (isinstance(result, dict) and result.get("key") == key and result.get("compacted") is False
                and confirmed_prepare_failure(logs)):
            config = json.loads(path.with_name("openclaw.json").read_text())
            base = config["plugins"]["entries"][PLUGIN]["config"]["memoryApiBaseUrl"]
            if idle_after_failure(base, state, sid):
                raise SettledHistoryFailure("prepare_compaction failed; scoped backend is idle")
        raise RuntimeError("Native sessions.compact did not confirm compaction")
    if result.get("key") != key:
        raise RuntimeError("Native compact returned a different Gateway session key")
    operation = {"task_id": "compact-" + digest(state["scope_id"] + ":" + sid),
                 "session_id": sid, "gateway_session_key": key,
                 "scope_id": state["scope_id"], "compact_completed": True}
    return {"operation": operation, "compact_result": result,
            "extraction_trigger": "agent_native_compact"}


def wait_ready(base, state, inputs):
    if inputs.get("scope_id") != state["scope_id"]:
        raise ValueError("Readiness scope does not match active episode")
    operation = inputs.get("operation") or {}
    sid = operation.get("session_id")
    if not sid or operation.get("compact_completed") is not True or operation.get("scope_id") != state["scope_id"]:
        raise ValueError("Readiness requires a successful compact operation for the active scope")
    identity = state["identity"]
    body = {"sessionId": sid, "timeoutSeconds": 1, "drainOutbox": False, "waitOutbox": False}
    timeout = float(inputs.get("timeout_seconds", 600))
    interval = float(inputs.get("interval_seconds", 2))
    if not math.isfinite(timeout) or not math.isfinite(interval) or interval < 0:
        raise ValueError("Readiness timeout and interval must be finite; interval must be non-negative")
    deadline = time.monotonic() + timeout
    retry_seen = False

    def remaining():
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise TimeoutError("Native compact/indexing did not settle before deadline")
        return budget

    def request(path, payload, **kwargs):
        while True:
            budget = remaining()
            try:
                result = backend(base, path, payload, identity, timeout=min(60, budget), **kwargs)
            except (TimeoutError, urllib.error.URLError) as exc:
                # Only readiness reads are retried; compact is never submitted here.
                if not isinstance(exc, TimeoutError) and not isinstance(exc.reason, TimeoutError):
                    raise
                time.sleep(min(interval, remaining()))
                continue
            remaining()
            return result

    def archived_session(path):
        context = request(path + "/context", {}, method="GET")
        archives = context.get("archives")
        archive_ids = []
        if isinstance(archives, list):
            archive_ids = [row["archive_id"] for row in archives
                           if isinstance(row, dict) and isinstance(row.get("archive_id"), str)
                           and row["archive_id"]]
        if context.get("session_id") != sid or not archive_ids:
            raise RuntimeError("Native compact session missing and no scoped archive was confirmed")
        return {"session_id": sid, "archive_ids": archive_ids}

    while True:
        idle = request("/api/v1/call/wait_until_idle", body)
        if idle.get("idle") is True:
            session_path = "/api/v1/sessions/" + urllib.parse.quote(sid, safe="")
            session = {}
            if idle.get("reason") == "session_not_found":
                # An empty live buffer can be released after durable compaction.
                session = archived_session(session_path)
            else:
                session = request(session_path, {}, method="GET")
                if int(session.get("commit_count", 0)) <= 0:
                    raise RuntimeError("Native compact has no archived history")
            drained = request("/api/v1/call/wait_until_idle",
                              {**body, "drainOutbox": True})
            drain = drained.get("drain") or {}
            # A batch drain can include other accounts; waitOutbox filters by this account.
            retry_seen |= bool(int(drain.get("failed", 0)) or int(drain.get("moved_to_dlq", 0)))
            settled = request("/api/v1/call/wait_until_idle",
                              {**body, "waitOutbox": True})
            outbox = settled.get("outbox") or {}
            if outbox.get("supported") is False or outbox.get("error"):
                raise RuntimeError("Backend cannot verify readiness")
            if int(outbox.get("failed", 0)):
                raise SettledHistoryFailure("Compacted session indexing failed")
            if retry_seen and "failed" not in outbox:
                raise RuntimeError("Backend cannot confirm indexing after a retry")
            if settled.get("idle") is True and "total" in outbox and int(outbox["total"]) == 0:
                missing = any(r.get("reason") == "session_not_found" for r in (idle, drained, settled))
                if missing:
                    if drain.get("failed") is None:
                        raise RuntimeError("Backend cannot confirm indexing for archived session")
                    if not session.get("archive_ids"):
                        session = archived_session(session_path)
                remaining()
                return {"session_id": sid, "history_archived": True, "session": session,
                        "backend_result": settled, "extraction_trigger": "agent_native_compact"}
        time.sleep(min(interval, remaining()))


def hook_failures(text):
    return [line for line in text.splitlines()
                if "[og-memory]" in line and any(marker in line.lower() for marker in ("http ", "failed", "compose returned null"))]


def check_ogmemory_hook_errors(text, phase=None):
    failures = hook_failures(text)
    if failures:
        details = [m.group(0) for line in failures
                   if (m := re.search(r"HTTP (?:[0-9]+ from )?[a-z_]+|compose returned null|failed", line, re.I))]
        raise RuntimeError("Native oGMemory hook failed: " + ", ".join(details)
                           + "; inspect OpenClaw/backend logs")


class RecallReceiptMissing(RuntimeError):
    pass


def check_qa_recall(text, session_id, expected_key):
    # The pinned native plugin emits these two lines consecutively, after the
    # null-result branch. Never combine unrelated markers from different calls.
    previous = ""
    for line in text.splitlines():
        if not line.strip():
            continue
        identity = re.search(r"\[og-memory\] assemble params keys: .*?, sessionKey=([^,]+), sessionId=(\S+)\s*$", line)
        if (identity and re.search(r"\[og-memory\] assemble return: \d+ msgs, ws_injected=(?:true|false),", previous)
                and identity[2] == session_id
                and (not expected_key or identity[1] == expected_key)):
            return {"session_id": session_id, "session_key": identity[1],
                    "recall_receipt": "native_assemble_return"}
        previous = line
    raise RecallReceiptMissing("No successful native assemble receipt for this QA session; recall unverified")


def require_main_agent(metadata):
    agent = str(metadata.get("agent_id") or os.environ.get("OPENCLAW_AGENT_ID") or "").strip().lower()
    if agent and agent != "main":
        raise ValueError("oGMemory plugin only supports the 'main' Agent")


def before_agent(path, config, state, request):
    metadata = request.get("metadata", {})
    require_main_agent(metadata)
    session_key = str(metadata.get("session_key") or "").lower()
    if session_key.startswith("agent:") and not session_key.startswith("agent:main:"):
        raise ValueError("Session key must belong to the 'main' Agent")
    phase = "ingest" if metadata.get("purpose") == "memory_ingest" else "qa"
    transport = os.environ.get("OPENCLAW_TRANSPORT", "cli")
    if transport == "http":
        if not state.get("gateway_ready") or state.get("config_sha256") != hashlib.sha256(path.with_name("openclaw.json").read_bytes()).hexdigest():
            raise ValueError("oGMemory Gateway has not loaded the active config; run lifecycle prepare/set_phase")
    elif not metadata.get("local"):
        raise ValueError("oGMemory CLI phase switching requires --local")
    elif request.get("system_prompt"):
        raise ValueError("oGMemory benchmark instructions require HTTP transport to keep retrieval input separate")
    if not state.get("active") or state.get("phase") != phase:
        raise ValueError("oGMemory runtime is inactive or in the wrong phase")
    if metadata.get("scope_id") != state.get("scope_id"):
        raise ValueError("oGMemory runtime scope does not match this task")
    entry = config["plugins"]["entries"][PLUGIN]["config"]
    if (entry.get("autoCapture") is not (phase == "ingest")
            or entry.get("compactTakeoverEnabled") is not True
            or entry.get("autoRecall") is not (phase == "qa")
            or any(entry.get(k) != v for k, v in state["identity"].items())
            or entry.get("authAccountId") != state["identity"]["accountId"]):
        raise ValueError("oGMemory native configuration does not match the active phase/identity")
    expected_key = ""
    if phase == "qa" and transport == "http":
        expected_key = session_key
        if not expected_key and metadata.get("session_id"):
            expected_key = f"agent:main:explicit:{metadata['session_id']}".lower()
        if not expected_key:
            raise ValueError("QA recall validation requires an explicit session key or ID")
        if not expected_key.startswith("agent:"):
            expected_key = f"agent:main:{expected_key}"
    return {"log_since": str(time.time()), "transport": transport,
            "phase": phase, "expected_session_key": expected_key}


def after_agent(path, inputs):
    result = inputs["agent_result"]
    phase = inputs["check_context"]["phase"]
    try:
        output = check_after_agent(path, inputs)
    except RecallReceiptMissing:
        if phase != "qa" or result.get("status") != "ok":
            raise
        answer = result.get("agent_answer") or result.get("text_output")
        if not isinstance(answer, str) or not answer.strip():
            turns = result.get("turns")
            if isinstance(turns, list):
                answer = next((turn["text"] for turn in reversed(turns)
                               if isinstance(turn, dict) and isinstance(turn.get("text"), str)
                               and turn["text"].strip()), "")
        if not isinstance(answer, str) or not answer.strip():
            raise
        return {"checked": True, "phase": phase, "recall_verified": False,
                "recall_verification_reason": "native_assemble_receipt_not_matched",
                "session_id": result["output"]["session_id"]}
    if phase == "qa" and result.get("status") == "ok":
        output["recall_verified"] = True
    return output


def check_after_agent(path, inputs):
    result = inputs["agent_result"]
    context = inputs["check_context"]
    if result.get("transport") != context["transport"]:
        raise ValueError("Agent transport changed after plugin validation")
    phase = context["phase"]
    sid = str(result.get("output", {}).get("session_id") or "")
    if context["transport"] == "http":
        if not sid:
            raise RuntimeError("Cannot resolve native Gateway session ID from OPENCLAW_STATE_DIR")
        command = ["docker", "logs", "--since", context["log_since"], gateway_container(path)]
        log_timeout = 20
        receipt_deadline = None
        while True:
            try:
                logs = subprocess.run(command, check=True, capture_output=True, text=True, timeout=log_timeout)
            except subprocess.TimeoutExpired as exc:
                if receipt_deadline is None:
                    raise
                raise RecallReceiptMissing(
                    "No successful native assemble receipt for this QA session; recall unverified"
                ) from exc
            text = logs.stdout + "\n" + logs.stderr
            if context.get("concurrent_qa"):
                # Some native errors carry no session identity. Never assign those to
                # a question based only on an overlapping Docker log time window.
                expected = {sid, context["expected_session_key"]}
                own = []
                for line in hook_failures(text):
                    ids = re.findall(r"\b(?:sessionKey|sessionId)=([^,\s]+)", line)
                    if expected.intersection(ids):
                        own.append(line)
                check_ogmemory_hook_errors("\n".join(own), phase)
            else:
                check_ogmemory_hook_errors(text, phase)
            if phase != "qa":
                return {"checked": True, "phase": phase}
            try:
                receipt = check_qa_recall(text, sid, context["expected_session_key"])
            except RecallReceiptMissing:
                if receipt_deadline is None:
                    receipt_deadline = time.monotonic() + 5
                time.sleep(min(0.25, max(0, receipt_deadline - time.monotonic())))
                log_timeout = receipt_deadline - time.monotonic()
                if log_timeout <= 0:
                    raise
            else:
                return {"checked": True, "phase": phase,
                        "receipt_observed_after_retry": receipt_deadline is not None, **receipt}

    text = result.get("stderr", "")
    if "og-memory: mode=remote" not in text:
        raise RuntimeError("Native oGMemory plugin was not confirmed loaded; inspect OpenClaw logs")
    check_ogmemory_hook_errors(text, phase)
    receipt = {}
    if phase == "qa":
        if not sid:
            raise RuntimeError("QA recall validation requires the actual Agent session ID")
        receipt = check_qa_recall(text, sid, context["expected_session_key"])
    return {"checked": True, "phase": phase, **receipt}


def run(request):
    inputs = request.get("inputs", {})
    action = request.get("action") or inputs.get("action")
    configured = os.environ.get("OGMEM_PLUGIN_STATE_FILE")
    if not configured:
        raise ValueError("OGMEM_PLUGIN_STATE_FILE must point to the dedicated phase.json")
    path = Path(configured).resolve()
    config = json.loads(path.with_name("openclaw.json").read_text())
    plugins = config.get("plugins", {})
    entry = plugins.get("entries", {}).get(PLUGIN, {})
    if plugins.get("slots", {}).get("contextEngine") != PLUGIN or not entry.get("enabled"):
        raise ValueError("Dedicated native oGMemory context engine is not enabled")
    if os.environ.get("OG_AUTH_ACCOUNT_ID"):
        raise ValueError("OG_AUTH_ACCOUNT_ID must be unset; account identity is episode-specific")
    transport = os.environ.get("OPENCLAW_TRANSPORT", "cli")
    if transport == "http":
        gateway_container(path)
        state_dir = os.environ.get("OPENCLAW_STATE_DIR")
        if not state_dir or Path(state_dir).resolve() != path.parent / "state":
            raise ValueError("OPENCLAW_STATE_DIR must point to this dedicated runtime's state directory")
    elif transport != "cli" or os.environ.get("MEMORY_BENCH_AGENT_LOCAL") != "1":
        raise ValueError("Use dedicated HTTP Gateway or OPENCLAW_TRANSPORT=cli with MEMORY_BENCH_AGENT_LOCAL=1")
    state = json.loads(path.read_text())
    owner = str(request.get("runtime_context", {}).get("run_dir") or "")
    if not owner:
        raise ValueError("runtime_context.run_dir is required")
    if state.get("active") and state.get("owner") != owner:
        raise ValueError("Runtime is owned by another active run; use a dedicated runtime")
    events = Path(str(path) + "." + digest(owner) + ".events.jsonl")
    output, artifacts = {}, []
    if action == "validate":
        props = json.loads((path.parent / "plugin/openclaw.plugin.json").read_text())["configSchema"]["properties"]
        if any(props.get(k, {}).get("type") != "boolean" for k in ("autoCapture", "autoRecall")):
            raise ValueError("Native oGMemory capture/recall switches are required")
        output = {"context_engine": PLUGIN, "phase_control": "native_autoCapture_autoRecall"}
    elif action == "before_agent":
        output = before_agent(path, config, state, inputs["agent_request"])
        if output["phase"] == "qa" and request["runtime_context"].get("concurrent_plugin_qa"):
            if transport != "http":
                raise ValueError("Concurrent oGMemory QA requires the dedicated HTTP Gateway")
            output["concurrent_qa"] = True
    elif action == "after_agent":
        output = after_agent(path, inputs)
    elif action == "prepare":
        scope = str(inputs.get("scope_id") or "")
        if not scope:
            raise ValueError("scope_id is required")
        require_main_agent(inputs)
        suffix = digest(owner + ":" + scope)
        state = {"active": True, "owner": owner, "phase": "ingest", "scope_id": scope,
            "identity": {"accountId": os.environ.get("OGMEM_ACCOUNT_ID", "memory-bench") + "-" + suffix,
                         "userId": "mbp-user-" + suffix, "agentId": "main"}}
        configure(path, config, state, "ingest")
        provenance = path.with_name("provenance.json")
        provenance_data = json.loads(provenance.read_text()) if provenance.exists() else {}
        provenance_data["extraction_trigger"] = "agent_native_compact"
        save(provenance, provenance_data)
        output = {"scope_id": scope, "identity": state["identity"],
                  "extraction_trigger": "agent_native_compact",
                  "runtime_version": os.environ.get("OGMEM_RUNTIME_VERSION", "unrecorded"),
                  "provenance": provenance_data}
    elif action == "finalize":
        configure(path, config, {**state, "active": False}, "inactive")
        output = {"inactive": True}
        if events.exists():
            archive = Path(owner) / "artifacts/memory_plugin/openclaw-ogmemory-events.jsonl"
            archive.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(events, archive)
            archive.chmod(0o600)
            recall_checks = {}
            with archive.open() as log:
                for line in log:
                    event = json.loads(line)
                    check = event.get("output", {})
                    if event.get("action") == "after_agent" and isinstance(check.get("recall_verified"), bool):
                        recall_checks[check["session_id"]] = check["recall_verified"]
            if recall_checks:
                verified = sum(recall_checks.values())
                total = len(recall_checks)
                output["recall_verification"] = {"verified": verified, "unverified": total - verified,
                                                 "checked_qa": total, "coverage": verified / total}
            artifacts.append({"kind": "memory_plugin_events", "path": str(archive),
                              "content_type": "application/x-ndjson"})
    else:
        if not state.get("active"):
            raise ValueError("prepare must run before phase or readiness actions")
        if action == "set_phase":
            phase = inputs.get("phase")
            if phase not in ("ingest", "qa"):
                raise ValueError("phase must be ingest or qa")
            recovering = inputs.get("recover_read_only") is True
            if recovering and (phase != "qa" or inputs.get("scope_id") != state["scope_id"] or transport != "http"):
                raise ValueError("Read-only recovery requires the same scoped HTTP Gateway")
            configure(path, config, state, phase, verify_native=recovering)
            output = {"phase": phase, "autoCapture": phase == "ingest", "autoRecall": phase == "qa"}
            if recovering:
                output["read_only_verified"] = True
        elif action == "commit":
            output = commit(path, state, inputs)
        elif action == "wait_ready":
            output = wait_ready(os.environ.get("OGMEM_API_URL") or entry["config"]["memoryApiBaseUrl"], state, inputs)
        else:
            raise ValueError(f"Unsupported action: {action}")
    if action != "finalize":
        with open(events, "a", opener=lambda n, f: os.open(n, f, 0o600)) as log:
            log.write(json.dumps({"action": action, "owner": owner,
                                  "scope_id": inputs.get("scope_id", state.get("scope_id") if state.get("owner") == owner else None),
                                  "output": output, "at": time.time()}) + "\n")
    return {"protocol_version": "memory-plugin/1", "status": "ok", "state": "completed",
            "operation": output.get("operation", {}), "output": output, "metrics": [], "artifacts": artifacts, "error": {}}


def main():
    if len(sys.argv) > 1:
        parser = argparse.ArgumentParser(description="Prepare a dedicated native oGMemory runtime")
        parser.add_argument("--source-config", type=Path, required=True)
        parser.add_argument("--upstream-plugin", type=Path, required=True)
        parser.add_argument("--destination", type=Path, required=True)
        parser.add_argument("--api-url", required=True)
        parser.add_argument("--openclaw-runtime-dir")
        parser.add_argument("--gateway-port", type=int)
        args = parser.parse_args()
        print(prepare_runtime(args.source_config, args.upstream_plugin, args.destination,
                              args.api_url, args.openclaw_runtime_dir, args.gateway_port))
        return
    try:
        result = run(json.load(sys.stdin))
    except Exception as exc:
        message = str(exc)
        for key, value in os.environ.items():
            if value and any(k in key.upper() for k in ("KEY", "TOKEN", "SECRET", "PASSWORD")):
                message = message.replace(value, "[REDACTED]")
        result = {"protocol_version": "memory-plugin/1", "status": "failed", "state": "failed",
                  "operation": {}, "output": {}, "metrics": [], "artifacts": [],
                  "error": {"code": type(exc).__name__, "message": message}}
    json.dump(result, sys.stdout)


if __name__ == "__main__":
    main()
