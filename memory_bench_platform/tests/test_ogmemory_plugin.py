import importlib.util
import json
import runpy
from pathlib import Path
from unittest.mock import patch

import pytest
from memory_bench_platform.integration import resolve_run_skill_bundle
from memory_bench_platform.compatibility import resolve_compatibility
from memory_bench_platform.composer import compose_run_plan
from memory_bench_platform.benchmark_scenario import BenchmarkScenario, RunBinding

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/memory_plugins/openclaw-ogmemory/scripts"


def load():
    spec = importlib.util.spec_from_file_location("ogmem_lifecycle", SCRIPTS / "run_lifecycle.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def upstream(tmp_path):
    path = tmp_path / "upstream"
    path.mkdir()
    (path / "index.js").write_text("export default {};")
    (path / "openclaw.plugin.json").write_text(json.dumps({"id": "og-memory-context-engine",
        "configSchema": {"properties": {k: {"type": "boolean"} for k in ("autoCapture", "autoRecall")}}}))
    return path


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENCLAW_AGENT_ID", raising=False)
    source = tmp_path / "source.json"
    source.write_text(json.dumps({"models": {"test": "secret"}, "agents": {
        "defaults": {"model": {"primary": "test/model"}, "workspace": "/shared"}}}))
    module = load()
    config = module.prepare_runtime(source, upstream(tmp_path), tmp_path / "isolated", "http://backend")
    state = config.with_name("phase.json")
    monkeypatch.setenv("OGMEM_PLUGIN_STATE_FILE", str(state))
    monkeypatch.setenv("MEMORY_BENCH_AGENT_LOCAL", "1")
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "cli")
    monkeypatch.delenv("OG_AUTH_ACCOUNT_ID", raising=False)
    def run(action, **inputs):
        return module.run({"action": action, "inputs": inputs,
                           "runtime_context": {"run_dir": str(tmp_path / "run")}})
    return state, module, run


def entry(state):
    return json.loads(state.with_name("openclaw.json").read_text())["plugins"]["entries"]["og-memory-context-engine"]["config"]


def test_native_configuration_phases_isolation_and_finalize(runtime, monkeypatch):
    monkeypatch.setenv("OGMEM_ACCOUNT_ID", "shared-account")
    state, module, run = runtime
    assert run("validate")["output"]["context_engine"] == "og-memory-context-engine"
    assert entry(state)["autoCapture"] is False
    run("prepare", scope_id="run:a")
    identity_a = json.loads(state.read_text())["identity"]
    assert entry(state)["authAccountId"] == identity_a["accountId"]
    assert entry(state)["autoCapture"] is True and entry(state)["autoRecall"] is False
    phase = run("set_phase", phase="ingest")["output"]
    assert phase == {"phase": "ingest", "autoCapture": True, "autoRecall": False}
    run("set_phase", phase="qa")
    assert entry(state)["autoCapture"] is False and entry(state)["autoRecall"] is True
    assert entry(state)["userId"] == identity_a["userId"]
    with pytest.raises(ValueError, match="another active run"):
        module.run({"action": "prepare", "inputs": {"scope_id": "run:b"},
                    "runtime_context": {"run_dir": "another"}})
    run("prepare", scope_id="run:b")
    identity_b = json.loads(state.read_text())["identity"]
    assert entry(state)["authAccountId"] == identity_b["accountId"]
    assert identity_a["accountId"] != identity_b["accountId"]
    assert all(i["accountId"].startswith("shared-account-") for i in (identity_a, identity_b))
    assert identity_b["userId"] != identity_a["userId"]
    assert identity_b["agentId"] == identity_a["agentId"] == "main"
    finalized = run("finalize")
    assert json.loads(state.read_text())["active"] is False
    assert entry(state)["autoCapture"] is False and entry(state)["autoRecall"] is False
    assert Path(finalized["artifacts"][0]["path"]).is_file()


def test_preparer_preserves_plugin_and_private_config(runtime):
    state, _, _ = runtime
    root = state.parent
    assert root.joinpath("plugin/index.js").read_text() == "export default {};"
    assert not root.joinpath("plugin/index.mjs").exists()
    assert state.with_name("openclaw.json").stat().st_mode & 0o777 == 0o600
    assert json.loads(root.joinpath("provenance.json").read_text())["phase_control"] == "native_autoCapture_autoRecall"
    config = json.loads(state.with_name("openclaw.json").read_text())
    assert config["tools"]["deny"] == ["*"]
    assert config["agents"]["defaults"]["workspace"] != "/shared"
    assert json.loads(root.parent.joinpath("source.json").read_text())["agents"]["defaults"]["workspace"] == "/shared"


def test_reject_old_plugin_and_existing_destination(tmp_path):
    module = load(); src = tmp_path / "source.json"; src.write_text('{}')
    plugin = upstream(tmp_path)
    dest = tmp_path / "runtime"
    module.prepare_runtime(src, plugin, dest, "http://backend")
    with pytest.raises(FileExistsError):
        module.prepare_runtime(src, plugin, dest, "http://backend")
    (plugin / "openclaw.plugin.json").write_text('{"id":"og-memory-context-engine","configSchema":{"properties":{}}}')
    with pytest.raises(ValueError, match="autoCapture"):
        module.prepare_runtime(src, plugin, tmp_path / "new", "http://backend")


def test_wait_uses_native_session_and_checks_index(runtime, monkeypatch):
    monkeypatch.setenv("OPENCLAW_AGENT_ID", "other")
    state, module, run = runtime
    run("prepare", scope_id="run:a", agent_id="main")
    assert entry(state)["agentId"] == "main"
    identity = json.loads(state.read_text())["identity"]; calls = []
    def backend(base, path, body, ident, **kw):
        calls.append((path, body, ident, kw))
        if kw.get("method") == "GET":
            return {"message_count": 2, "commit_count": 1, "pending_tokens": 0}
        return {"idle": True, "reason": "idle", "drain": {"failed": 0}, "outbox": {"total": 0}}
    monkeypatch.setattr(module, "backend", backend)
    result = run("wait_ready", scope_id="run:a", operation={"compact_completed": True, "scope_id": "run:a", "session_id": "native-id"})
    assert result["output"]["history_archived"] is True
    assert len(calls) == 4 and calls[0][1]["sessionId"] == "native-id"
    assert identity["agentId"] == "main"
    assert all(c[2] == identity for c in calls)
    with pytest.raises(ValueError, match="scope"):
        run("wait_ready", scope_id="wrong", operation={"compact_completed": True, "scope_id": "run:a", "session_id": "native-id"})


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("dead_letter", ["none", "own", "peer"])
def test_index_retry_in_sample_account(runtime, monkeypatch, pooled, dead_letter):
    _, module, run = runtime
    if pooled:
        monkeypatch.setenv("MEMORY_BENCH_POOL_RUN_DIR", "/pool")
    account = run("prepare", scope_id="sample-a")["output"]["identity"]["accountId"]
    attempts = []
    def backend(base, path, body, identity, **options):
        assert identity["accountId"] == account
        if options.get("method") == "GET":
            return {"commit_count": 1}
        if body["drainOutbox"]:
            attempts.append(account)
            return {"drain": {"failed": int(len(attempts) == 1), "moved_to_dlq": int(dead_letter != "none")}}
        pending = int(body.get("waitOutbox") and len(attempts) == 1)
        return {"idle": not pending, "outbox": {"total": pending, "failed": int(dead_letter == "own")}}
    monkeypatch.setattr(module, "backend", backend)
    args = dict(scope_id="sample-a", operation={"compact_completed": True, "scope_id": "sample-a", "session_id": "native-id"}, interval_seconds=0)
    if dead_letter == "own":
        with pytest.raises(module.SettledHistoryFailure, match="indexing failed"):
            run("wait_ready", **args)
    else:
        assert run("wait_ready", **args)["output"]["history_archived"]
        assert len(attempts) == 2


@pytest.mark.parametrize("kind", ["missing", "empty", "index_failure", "unsupported"])
def test_no_false_readiness(runtime, monkeypatch, kind):
    _, module, run = runtime; run("prepare", scope_id="run:a")
    def backend(base, path, body, identity, **kw):
        if kind == "missing": return {"idle": True, "reason": "session_not_found"}
        if kw.get("method") == "GET":
            return {"message_count": 0, "commit_count": 0} if kind == "empty" else {"commit_count": 1}
        return {"idle": True, "drain": {"failed": 1 if kind == "index_failure" else 0},
                "outbox": {"total": 0, "supported": kind != "unsupported"}}
    monkeypatch.setattr(module, "backend", backend)
    with pytest.raises(RuntimeError):
        run("wait_ready", scope_id="run:a", operation={"compact_completed": True, "scope_id": "run:a", "session_id": "native"})


def test_short_history_is_buffered_not_reported_as_extracted(runtime, monkeypatch):
    _, module, run = runtime; run("prepare", scope_id="run:a"); calls = []
    def backend(base, path, body, identity, **kw):
        calls.append(path)
        return {"message_count": 2, "commit_count": 0, "pending_tokens": 40} if kw.get("method") == "GET" else {"idle": True}
    monkeypatch.setattr(module, "backend", backend)
    with pytest.raises(RuntimeError, match="no archived history"):
        run("wait_ready", scope_id="run:a", operation={"compact_completed": True, "scope_id": "run:a", "session_id": "short"})
    assert len(calls) == 2


def test_timeout_and_gateway_rejection(runtime, monkeypatch):
    _, module, run = runtime; run("prepare", scope_id="run:a")
    with pytest.raises(TimeoutError):
        run("wait_ready", scope_id="run:a", operation={"compact_completed": True, "scope_id": "run:a", "session_id": "native"}, timeout_seconds=0)
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "http")
    with pytest.raises(ValueError, match="OGMEM_GATEWAY_CONTAINER"):
        run("validate")


def test_gateway_restart_failure_leaves_phase_unready(runtime, monkeypatch):
    import subprocess
    state, module, run = runtime
    run("prepare", scope_id="run:a")
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "http")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state.parent / "state"))
    monkeypatch.setattr(module.gateway_recovery, "dedicated_container", lambda path, env: "dedicated")
    def fail(*a, **kw):
        raise subprocess.CalledProcessError(1, a[0])
    monkeypatch.setattr(module.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        run("set_phase", phase="qa")
    assert json.loads(state.read_text())["gateway_ready"] is False


def test_gateway_control_rejects_unowned_container(runtime, monkeypatch):
    from types import SimpleNamespace
    state, module, _ = runtime
    monkeypatch.setenv("OGMEM_GATEWAY_CONTAINER", "shared")
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout='[{"Config":{"Labels":{}},"Mounts":[]}]'))
    with pytest.raises(ValueError, match="label"):
        module.gateway_container(state)


def test_http_prepare_leaves_agent_expansion_to_gateway(runtime, monkeypatch):
    state, module, run = runtime
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "http")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state.parent / "state"))
    monkeypatch.setattr(module, "gateway_container", lambda path: "gateway")
    monkeypatch.setattr(module.gateway_recovery, "restart_dedicated_gateway", lambda *args, **kwargs: None)
    monkeypatch.delenv("GATEWAY_AGENT_ID", raising=False)
    path = state.with_name("openclaw.json")
    config = json.loads(path.read_text())
    config["agents"]["list"] = [{"id": "${GATEWAY_AGENT_ID}"}]
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="'main' Agent"):
        run("prepare", scope_id="a", agent_id="bench")
    assert not json.loads(state.read_text())["active"]
    assert run("prepare", scope_id="a", agent_id="main")["output"]["identity"]["agentId"] == "main"
    assert json.loads(path.read_text())["agents"]["list"] == [{"id": "${GATEWAY_AGENT_ID}"}]
    assert entry(state)["agentId"] == "main"


@pytest.mark.parametrize("metadata", [{"agent_id": "bench"}, {"session_key": "agent:bench:qa"}])
def test_reject_non_main_request(runtime, metadata):
    _, _, run = runtime
    run("prepare", scope_id="a", agent_id="main")
    with pytest.raises(ValueError, match="'main' Agent"):
        run("before_agent", agent_request={"metadata": metadata})


@pytest.mark.parametrize("configured, env, expected", [
    ("MAIN", "Other", "main"), (None, "Main", "main"), (None, None, "main"),
    ("Bench QA", None, None), (None, "bench", None),
])
def test_plugin_resolves_and_plan_commits_before_waiting(tmp_path, monkeypatch, configured, env, expected):
    monkeypatch.delenv("OPENCLAW_AGENT_ID", raising=False)
    monkeypatch.delenv("OPENCLAW_POOL_ENABLED", raising=False)
    if env:
        monkeypatch.setenv("OPENCLAW_AGENT_ID", env)
    bundle = resolve_run_skill_bundle("longmemeval", "openclaw", "ogmemory", "agent_plugin")
    scenario = BenchmarkScenario.model_validate({"benchmark_id": "longmemeval", "samples": [{
        "sample_id": "a", "timeline": [
            {"event_id": "s1", "type": "conversation", "payload": {"content": "History"}},
            {"event_id": "qa", "type": "checkpoint", "evaluation": {"target": "qa_answer",
                "questions": [{"question_id": "q1", "question": "What?", "reference": "fact"}]}}]}]})
    binding = RunBinding(benchmark_id="longmemeval", agent_id="openclaw", memory_id="ogmemory",
        memory_integration="agent_plugin", memory_plugin_id="openclaw-ogmemory", run_id="test",
        agent_runtime_id=configured)
    compatibility = resolve_compatibility(scenario, binding, agent=bundle.agent,
        memory=bundle.memory, memory_plugin=bundle.memory_plugin)
    assert compatibility.compatible
    if expected is None:
        with pytest.raises(ValueError, match="only supports the 'main' Agent"):
            compose_run_plan(scenario, binding, compatibility.resolved_capabilities)
        return
    plan = compose_run_plan(scenario, binding, compatibility.resolved_capabilities)
    waits = [s for s in plan["steps"] if s["inputs"].get("action") == "wait_ready"]
    commits = [s for s in plan["steps"] if s["inputs"].get("action") == "commit"]
    prepare = next(s for s in plan["steps"] if s["inputs"].get("action") == "prepare")
    assert prepare["inputs"]["agent_id"] == commits[0]["inputs"]["agent_id"] == expected
    requests = [s["inputs"] for s in plan["steps"] if "metadata" in s["inputs"]]
    assert [r["metadata"]["purpose"] for r in requests] == ["memory_ingest", "memory_qa"]
    runner = runpy.run_path(str(ROOT / "skills/agents/openclaw/scripts/run_task.py"))
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path))
    store = tmp_path / "agents" / expected / "sessions/sessions.json"
    store.parent.mkdir(parents=True)
    for request in requests:
        assert request["metadata"]["agent_id"] == expected
        key = f"agent:{expected}:{request['metadata']['session_key']}".lower()
        store.write_text(json.dumps({key: {"sessionId": "native-id"}}))
        with patch("urllib.request.urlopen") as http:
            http.return_value.__enter__.return_value.read.return_value = b'{"output_text":"ok"}'
            result = runner["run_openclaw_http"](request)
        assert result["output"]["session_id"] == "native-id"
    assert len(waits) == len(commits) == 1
    assert "session_handle" in commits[0]["inputs"]
    assert waits[0]["inputs"]["operation"] == {"$ref": f"steps.{commits[0]['step_id']}.output.operation"}
    assert commits[0]["step_id"] in waits[0]["depends_on"]


@pytest.mark.parametrize("failure", ["scope", "local", "phase", "hook", "missing_plugin", None])
def test_plugin_checks_native_phase_and_result(runtime, failure):
    _, _, run = runtime
    run("prepare", scope_id="run:a")
    metadata = {"purpose": "memory_ingest", "scope_id": "run:a", "local": True}
    if failure == "scope": metadata["scope_id"] = "wrong"
    if failure == "local": metadata["local"] = False
    if failure == "phase": run("set_phase", phase="qa")
    stderr = "[plugins] og-memory: mode=remote"
    if failure == "hook": stderr += "\n[og-memory] HTTP 500 from after_turn"
    if failure == "missing_plugin": stderr = ""
    def invoke():
        context = run("before_agent", agent_request={"metadata": metadata})["output"]
        return run("after_agent", check_context=context,
                   agent_result={"transport": "cli", "stderr": stderr})
    if failure:
        with pytest.raises((ValueError, RuntimeError)): invoke()
    else:
        assert invoke()["output"]["checked"] is True


@pytest.mark.parametrize("failure", [None, "stale_config", "identity", "hook", "missing_session"])
def test_http_agent_checks_retain_native_guards(runtime, monkeypatch, failure):
    import hashlib
    from types import SimpleNamespace
    state, module, run = runtime
    run("prepare", scope_id="run:a")
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "http")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state.parent / "state"))
    monkeypatch.setattr(module.gateway_recovery, "dedicated_container", lambda path, env: "dedicated")
    if failure == "identity":
        cfg = json.loads(state.with_name("openclaw.json").read_text())
        cfg["plugins"]["entries"][module.PLUGIN]["config"]["userId"] = "wrong"
        module.save(state.with_name("openclaw.json"), cfg)
    data = json.loads(state.read_text())
    data.update(gateway_ready=True, config_sha256=hashlib.sha256(state.with_name("openclaw.json").read_bytes()).hexdigest())
    if failure == "stale_config": data["config_sha256"] = "stale"
    module.save(state, data)
    def logs(cmd, **kw):
        assert cmd[:3] == ["docker", "logs", "--since"]
        assert float(cmd[3]) > 0
        return SimpleNamespace(stdout="[og-memory] HTTP 500 from compose" if failure == "hook" else "", stderr="")
    monkeypatch.setattr(module.subprocess, "run", logs)
    def invoke():
        request = {"system_prompt": "Reply INGEST_OK", "metadata": {"purpose": "memory_ingest", "scope_id": "run:a"}}
        check = run("before_agent", agent_request=request)["output"]
        return run("after_agent", check_context=check, agent_result={"transport": "http",
                   "output": {"session_id": "" if failure == "missing_session" else "gateway-uuid"}})
    if failure:
        with pytest.raises((ValueError, RuntimeError)): invoke()
    else:
        assert invoke()["output"]["checked"] is True


def test_real_plugin_protocol_brackets_generic_agent(runtime):
    from memory_bench_platform.integration import run_memory_plugin_task, build_run_contract
    from memory_bench_platform.protocol import StepRecord, WorkflowRuntimeContext
    from memory_bench_platform.workflow_operators import _execute_agent
    state, _, run = runtime
    run("prepare", scope_id="run:a")
    # Use the actual JSON subprocess protocol, not an in-process lifecycle mock.
    ctx = WorkflowRuntimeContext(run_id="run", run_dir=str(state.parent.parent / "run"),
        benchmark_id="locomo", agent_id="openclaw", memory_integration="agent_plugin",
        memory_plugin_id="openclaw-ogmemory",
        run_contract=build_run_contract("locomo", "openclaw", "ogmemory", "agent_plugin"))
    step = StepRecord(step_id="ingest", case_id="case", name="ingest", operator_kind="agent",
        inputs={"messages": [{"role": "user", "content": "history"}],
                "metadata": {"purpose": "memory_ingest", "scope_id": "run:a", "local": True}})
    result = _execute_agent(step, "openclaw", lambda *args: {
        "status": "ok", "transport": "cli", "stderr": "og-memory: mode=remote",
        "turns": [{"text": "INGEST_OK"}]}, ctx, run_memory_plugin_task)
    assert result["agent_answer"] == "INGEST_OK"
    actions = [json.loads(line)["action"] for line in Path(str(state)+"."+load().digest(str(state.parent.parent / "run"))+".events.jsonl").read_text().splitlines()]
    assert actions[-2:] == ["before_agent", "after_agent"]


@pytest.mark.parametrize("kind", ["success", "empty", "missing", "null", "preliminary", "wrong_id", "wrong_key", "unpaired", "success_then_null"])
def test_qa_reports_current_session_recall_verification(runtime, monkeypatch, kind):
    from types import SimpleNamespace
    state, module, run = runtime
    run("prepare", scope_id="run:a")
    run("set_phase", phase="qa")
    context = run("before_agent", agent_request={"metadata": {
        "purpose": "memory_qa", "scope_id": "run:a", "local": True}})["output"]
    context.update(transport="http", expected_session_key="agent:main:qa")
    monkeypatch.setattr(module.gateway_recovery, "dedicated_container", lambda path, env: "dedicated")
    sid = "other" if kind == "wrong_id" else "current"
    key = "agent:main:other" if kind == "wrong_key" else "agent:main:qa"
    success = f"[og-memory] assemble return: 2 msgs, ws_injected={'false' if kind == 'empty' else 'true'}, first_3_roles=user,user"
    identity = f"[og-memory] assemble params keys: sessionId,sessionKey,messages, sessionKey={key}, sessionId={sid}"
    text = success + "\n" + identity
    if kind == "missing": text = ""
    if kind == "null": text = "[og-memory] compose returned null - check CE server logs"
    if kind == "preliminary": text = "[og-memory] compose result keys: messages\n[og-memory] assemble: identity=x\n" + identity
    if kind == "unpaired": text = success + "\n[og-memory] another call\n" + identity
    if kind == "success_then_null": text += "\n[og-memory] compose returned null - check CE server logs"
    def logs(cmd, **kwargs):
        assert cmd == ["docker", "logs", "--since", context["log_since"], "dedicated"]
        return SimpleNamespace(stdout=text, stderr="")
    monkeypatch.setattr(module.subprocess, "run", logs)
    now = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(module.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    inputs = {"check_context": context, "agent_result": {"status": "ok", "transport": "http",
              "output": {"session_id": "current"}, "turns": [{"text": "An answer"}]}}
    if kind in ("null", "success_then_null"):
        with pytest.raises(RuntimeError, match="Native oGMemory hook failed"):
            module.after_agent(state, inputs)
    else:
        result = module.after_agent(state, inputs)
        assert result["checked"] and result["session_id"] == "current"
        assert result["recall_verified"] is (kind in ("success", "empty"))
        if not result["recall_verified"]:
            assert result["recall_verification_reason"] == "native_assemble_receipt_not_matched"
            inputs["agent_result"]["turns"] = [{"text": "  "}]
            with pytest.raises(module.RecallReceiptMissing):
                module.after_agent(state, inputs)
            inputs["agent_result"]["status"] = "failed"
            inputs["agent_result"]["turns"] = [{"text": "Partial answer"}]
            with pytest.raises(module.RecallReceiptMissing):
                module.after_agent(state, inputs)


@pytest.mark.parametrize("phase", ["ingest", "qa"])
def test_after_turn_processing_is_no_longer_expected(phase):
    module = load()
    text = '[og-memory] HTTP 503 from after_turn: {"status":"processing"}'
    with pytest.raises(RuntimeError): module.check_ogmemory_hook_errors(text, phase)


@pytest.mark.parametrize("metadata, expected", [
    ({"session_key": "QA:One"}, "agent:main:qa:one"),
    ({"session_key": "agent:main:QA"}, "agent:main:qa"),
    ({"session_id": "ABC"}, "agent:main:explicit:abc"),
    ({}, None),
])
def test_qa_expected_gateway_session(runtime, monkeypatch, metadata, expected):
    import hashlib
    state, module, run = runtime
    run("prepare", scope_id="run:a")
    run("set_phase", phase="qa")
    config = json.loads(state.with_name("openclaw.json").read_text())
    data = json.loads(state.read_text())
    data.update(gateway_ready=True, config_sha256=hashlib.sha256(state.with_name("openclaw.json").read_bytes()).hexdigest())
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "http")
    request = {"metadata": {"purpose": "memory_qa", "scope_id": "run:a", **metadata}}
    if expected:
        assert module.before_agent(state, config, data, request)["expected_session_key"] == expected
    else:
        with pytest.raises(ValueError, match="explicit session"):
            module.before_agent(state, config, data, request)


def test_event_archive_is_per_owner_and_preserves_samples(runtime, tmp_path):
    state, module, run = runtime
    run("prepare", scope_id="old-scope")
    old_identity = json.loads(state.read_text())["identity"]["userId"]
    first = Path(run("finalize")["artifacts"][0]["path"]).read_text()
    def next_run(action, **inputs):
        return module.run({"action": action, "inputs": inputs,
                           "runtime_context": {"run_dir": str(tmp_path / "run-two")}})
    next_run("validate")
    next_run("prepare", scope_id="new-a")
    next_run("prepare", scope_id="new-b")
    second = Path(next_run("finalize")["artifacts"][0]["path"]).read_text()
    assert "old-scope" in first
    assert "old-scope" not in second and old_identity not in second
    assert "new-a" in second and "new-b" in second
    assert Path(tmp_path / "run/artifacts/memory_plugin/openclaw-ogmemory-events.jsonl").read_text() == first


@pytest.mark.parametrize("slow_call", [1, 2, 3, 4])
def test_readiness_rejects_success_after_deadline(runtime, monkeypatch, slow_call):
    _, module, run = runtime
    run("prepare", scope_id="run:a")
    clock = [0.0]
    calls = []
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    def backend(base, path, body, identity, **kw):
        calls.append(kw["timeout"])
        assert 0 < kw["timeout"] <= 0.5 - clock[0]
        clock[0] += 0.6 if len(calls) == slow_call else 0.01
        if kw.get("method") == "GET":
            return {"message_count": 2, "commit_count": 1}
        return {"idle": True, "outbox": {"total": 0}}
    monkeypatch.setattr(module, "backend", backend)
    with pytest.raises(TimeoutError):
        run("wait_ready", scope_id="run:a", operation={"compact_completed": True, "scope_id": "run:a", "session_id": "s"}, timeout_seconds=0.5)
    assert len(calls) == slow_call


def test_readiness_sleep_is_limited_to_remaining_budget(runtime, monkeypatch):
    _, module, run = runtime
    run("prepare", scope_id="run:a")
    clock, sleeps = [0.0], []
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module, "backend", lambda *a, **kw: {"idle": False})
    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds
    monkeypatch.setattr(module.time, "sleep", sleep)
    with pytest.raises(TimeoutError):
        run("wait_ready", scope_id="run:a", operation={"compact_completed": True, "scope_id": "run:a", "session_id": "s"},
            timeout_seconds=0.5, interval_seconds=2)
    assert sleeps == [0.5]


@pytest.mark.parametrize("kind", ["ok", "false", "wrong_key", "failed", "missing_handle", "wrong_scope", "qa", "stale_config"])
def test_commit_uses_native_gateway_transcript(runtime, monkeypatch, kind):
    import hashlib
    from types import SimpleNamespace
    state, module, run = runtime
    run("prepare", scope_id="run:a")
    data = json.loads(state.read_text())
    data.update(gateway_ready=True, config_sha256=hashlib.sha256(state.with_name("openclaw.json").read_bytes()).hexdigest())
    if kind == "qa": data["phase"] = "qa"
    if kind == "stale_config": data["config_sha256"] = "stale"
    module.save(state, data)
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "http")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state.parent / "state"))
    monkeypatch.setattr(module.gateway_recovery, "dedicated_container", lambda path, env: "dedicated")
    calls = []
    def compact(cmd, **kw):
        if cmd[:2] == ["docker", "logs"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        calls.append(cmd)
        assert cmd[:7] == ["docker", "exec", "dedicated", "openclaw", "gateway", "call", "sessions.compact"]
        assert json.loads(cmd[cmd.index("--params") + 1]) == {"key": "agent:main:ingest"}
        assert kw["timeout"] == 630
        return SimpleNamespace(stdout="plugin loaded\n" + json.dumps({"ok": kind != "failed",
            "compacted": kind != "false", "key": "other" if kind == "wrong_key" else "agent:main:ingest"}))
    monkeypatch.setattr(module.subprocess, "run", compact)
    inputs = {"scope_id": "wrong" if kind == "wrong_scope" else "run:a",
              "session_handle": {} if kind == "missing_handle" else {
                  "session_id": "native-id", "gateway_session_key": "agent:main:ingest"}}
    if kind != "ok":
        with pytest.raises((ValueError, RuntimeError)): run("commit", **inputs)
        if kind in ("missing_handle", "wrong_scope", "qa", "stale_config"): assert not calls
        return
    result = run("commit", **inputs)["output"]
    assert result["operation"]["session_id"] == "native-id"
    assert result["operation"]["compact_completed"] is True
    assert result["extraction_trigger"] == "agent_native_compact"
    monkeypatch.setattr(module, "backend", lambda *a, **kw:
        {"commit_count": 1} if kw.get("method") == "GET" else {"idle": True, "outbox": {"total": 0}})
    assert run("wait_ready", scope_id="run:a", operation=result["operation"])["output"]["history_archived"]


def test_readiness_requires_compact_receipt(runtime):
    _, _, run = runtime
    run("prepare", scope_id="run:a")
    with pytest.raises(ValueError, match="successful compact"):
        run("wait_ready", scope_id="run:a", session_handle={"session_id": "buffered"})


@pytest.mark.parametrize("compacted", [True, False])
def test_commit_through_framework_subprocess_protocol(runtime, tmp_path, monkeypatch, compacted):
    import hashlib
    import os
    import sys
    from memory_bench_platform.integration import run_memory_plugin_task
    from memory_bench_platform.protocol import MemoryPluginTaskInput, WorkflowRuntimeContext

    state, module, run = runtime
    run("prepare", scope_id="run:a")
    data = json.loads(state.read_text())
    data.update(gateway_ready=True,
                config_sha256=hashlib.sha256(state.with_name("openclaw.json").read_bytes()).hexdigest())
    module.save(state, data)
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "http")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state.parent / "state"))
    monkeypatch.setenv("OGMEM_GATEWAY_CONTAINER", "dedicated")
    # Exercise the real lifecycle JSON subprocess and framework validation;
    # replace only the external Docker/Gateway boundary.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(f"#!{sys.executable}\n" + """import json, os, sys
from pathlib import Path
runtime = str(Path(os.environ["OGMEM_PLUGIN_STATE_FILE"]).parent)
if sys.argv[1:] == ["inspect", "dedicated"]:
    print(json.dumps([{"Config": {"Labels": {"memory-bench.runtime": runtime}},
                       "Mounts": [{"Source": runtime}]}]))
else:
    assert sys.argv[1:7] == ["exec", "dedicated", "openclaw", "gateway", "call", "sessions.compact"]
    key = json.loads(sys.argv[sys.argv.index("--params") + 1])["key"]
    print(json.dumps({"ok": True, "compacted": """ + repr(compacted) + """, "key": key}))
""")
    docker.chmod(0o700)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    result = run_memory_plugin_task("openclaw-ogmemory", MemoryPluginTaskInput(
        task_id="commit-history", action="commit", idempotency_key="commit-history",
        scope_id="run:a", checkpoint_id="checkpoint",
        runtime_context=WorkflowRuntimeContext(run_id="run", run_dir=str(tmp_path / "run"),
            benchmark_id="locomo", agent_id="openclaw", memory_integration="agent_plugin",
            memory_plugin_id="openclaw-ogmemory"),
        inputs={"scope_id": "run:a", "session_handle": {
            "session_id": "native-id", "gateway_session_key": "agent:main:ingest"}}))
    if not compacted:
        assert result.status == "failed"
        assert "did not confirm compaction" in result.error["message"]
        assert "task_id" not in result.operation
        return
    assert result.status == "ok"
    assert result.operation == result.output["operation"]
    assert result.operation["task_id"] == "compact-" + module.digest("run:a:native-id")
    assert result.operation["session_id"] == "native-id"
    assert result.operation["gateway_session_key"] == "agent:main:ingest"
    assert result.operation["checkpoint_id"] == "checkpoint"
    assert result.operation["scope_id"] == "run:a"
    assert result.operation["compact_completed"] is True


def test_qa_with_unverified_recall_reaches_judge_and_is_reported(runtime, monkeypatch, tmp_path):
    from memory_bench_platform import workflow
    from memory_bench_platform.integration import build_run_contract
    from memory_bench_platform.protocol import CaseRecord, ExecutionSpec, StepRecord, WorkflowRuntimeContext

    _, _, run = runtime
    run("prepare", scope_id="run:a")
    run("set_phase", phase="qa")
    ctx = WorkflowRuntimeContext(run_id="run", run_dir=str(tmp_path / "run"),
        benchmark_id="locomo", agent_id="openclaw", memory_integration="agent_plugin",
        memory_plugin_id="openclaw-ogmemory",
        run_contract=build_run_contract("locomo", "openclaw", "ogmemory", "agent_plugin"))
    case = CaseRecord(case_id="qa", run_id="run", title="qa", goal="answer",
                      capability="memory/question-answering", reference={"expected_answer": "Paris"})
    step = StepRecord(step_id="answer", case_id="qa", name="answer", operator_kind="agent",
        inputs={"metadata": {"purpose": "memory_qa", "scope_id": "run:a", "local": True}})
    monkeypatch.setattr(workflow, "run_agent_task", lambda *args: {
        "status": "ok", "transport": "cli", "stderr": "og-memory: mode=remote",
        "output": {"session_id": "qa-session"}, "turns": [{"text": "Paris"}]})

    result = workflow.execute_cases(run_id="run", agent_id="openclaw", runtime_context=ctx,
        cases=[case], steps=[step], execution_spec=ExecutionSpec(), run_dir=tmp_path / "run")
    assert result["step_results"][0].status == "passed"
    assert result["judge_results"][0].passed is True
    assert run("finalize")["output"]["recall_verification"] == {
        "verified": 0, "unverified": 1, "checked_qa": 1, "coverage": 0.0}


@pytest.mark.parametrize("timeout_on_retry", [False, True])
def test_qa_log_timeout_only_degrades_during_receipt_retry(runtime, monkeypatch, timeout_on_retry):
    from types import SimpleNamespace

    state, module, _ = runtime
    monkeypatch.setattr(module.gateway_recovery, "dedicated_container", lambda path, env: "dedicated")
    budgets = []

    def logs(command, **kwargs):
        budgets.append(kwargs["timeout"])
        if timeout_on_retry and len(budgets) == 1:
            return SimpleNamespace(stdout="", stderr="")
        raise module.subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(module.subprocess, "run", logs)
    inputs = {
        "check_context": {"transport": "http", "phase": "qa", "log_since": "1",
                          "expected_session_key": "agent:main:qa"},
        "agent_result": {"status": "ok", "transport": "http",
                         "output": {"session_id": "qa-session"}, "turns": [{"text": "Paris"}]},
    }
    if timeout_on_retry:
        output = module.after_agent(state, inputs)
        assert output["recall_verified"] is False
        assert output["recall_verification_reason"] == "native_assemble_receipt_not_matched"
        assert len(budgets) == 2 and 0 < budgets[1] <= 5
    else:
        with pytest.raises(module.subprocess.TimeoutExpired):
            module.after_agent(state, inputs)
        assert budgets == [20]


@pytest.mark.parametrize("wrapped", [False, True])
def test_readiness_retries_read_timeout_within_total_budget(runtime, monkeypatch, wrapped):
    _, module, run = runtime
    run("prepare", scope_id="run:a")
    clock, calls = [0.0], []
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    def backend(base, path, body, identity, **kw):
        calls.append(path)
        assert "compact" not in path
        if len(calls) == 1:
            clock[0] += 60
            error = TimeoutError("busy serving another sample")
            raise module.urllib.error.URLError(error) if wrapped else error
        if kw.get("method") == "GET":
            return {"message_count": 2, "commit_count": 1, "pending_tokens": 0}
        return {"idle": True, "reason": "idle", "drain": {"failed": 0}, "outbox": {"total": 0}}
    monkeypatch.setattr(module, "backend", backend)
    result = run("wait_ready", scope_id="run:a", operation={"compact_completed": True, "scope_id": "run:a", "session_id": "s"}, timeout_seconds=65, interval_seconds=1)
    assert result["output"]["history_archived"]
    assert len(calls) == 5 and clock[0] == 61


def test_readiness_timeouts_exhaust_total_budget(runtime, monkeypatch):
    _, module, run = runtime
    run("prepare", scope_id="run:a")
    clock, calls = [0.0], []
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    def backend(*args, **kw):
        calls.append(kw["timeout"])
        clock[0] += kw["timeout"]
        raise TimeoutError("busy")
    monkeypatch.setattr(module, "backend", backend)
    with pytest.raises(TimeoutError, match="deadline"):
        run("wait_ready", scope_id="run:a", operation={"compact_completed": True, "scope_id": "run:a", "session_id": "s"}, timeout_seconds=65, interval_seconds=1)
    assert calls == [60, 4] and clock[0] == 65

def test_concurrent_qa_attributes_gateway_errors_per_session(runtime, monkeypatch):
    from types import SimpleNamespace
    state, module, _ = runtime
    monkeypatch.setattr(module.gateway_recovery, "dedicated_container", lambda path, env: "dedicated")
    lines = ["[og-memory] compose returned null",
             "[og-memory] compose failed sessionId=q4"]
    for sid in ("q1", "q2", "q3"):
        lines.extend(["[og-memory] assemble return: 2 msgs, ws_injected=true,",
                      f"[og-memory] assemble params keys: sessionKey, sessionKey=agent:main:{sid}, sessionId={sid}"])
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        stdout="\n".join(lines), stderr=""))
    for sid in ("q1", "q2", "q3", "q4"):
        inputs = {"check_context": {"transport": "http", "phase": "qa", "log_since": "1",
                  "concurrent_qa": True, "expected_session_key": f"agent:main:{sid}"},
                  "agent_result": {"status": "ok", "transport": "http", "output": {"session_id": sid},
                                   "turns": [{"text": "Paris"}]}}
        if sid == "q4":
            with pytest.raises(RuntimeError, match="Native oGMemory hook failed"):
                module.after_agent(state, inputs)
        else:
            assert module.after_agent(state, inputs)["recall_verified"]


@pytest.mark.parametrize("terminal,idle,recoverable", [(True, True, True), (False, True, False), (True, False, False)])
def test_failed_native_prepare_requires_terminal_receipt_and_idle(runtime, monkeypatch, terminal, idle, recoverable):
    import hashlib
    from types import SimpleNamespace
    path, module, run = runtime
    run("prepare", scope_id="r:a")
    state = json.loads(path.read_text())
    state.update(gateway_ready=True, config_sha256=hashlib.sha256(path.with_name("openclaw.json").read_bytes()).hexdigest())
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "http")
    monkeypatch.setattr(module.gateway_recovery, "dedicated_container", lambda path, env: "dedicated")
    def docker(cmd, **kwargs):
        if cmd[1] == "exec":
            return SimpleNamespace(stdout=json.dumps({"ok": False, "compacted": False, "key": "key"}))
        assert cmd[:3] == ["docker", "logs", "--since"]
        message = ('[og-memory] HTTP 500 from prepare_compaction, body: '
                   '{"request_id":"","request_status":"FAILED","retry_action":"manual_review"}'
                   if terminal else "[og-memory] prepare_compaction timed out")
        return SimpleNamespace(returncode=0, stderr=message, stdout="")
    def backend(base, endpoint, payload, identity, **kwargs):
        assert endpoint.endswith("wait_until_idle") and payload["sessionId"] == "sid"
        assert not payload["drainOutbox"] and identity == state["identity"]
        return {"idle": idle, "outbox": {"total": 0}}
    monkeypatch.setattr(module.subprocess, "run", docker)
    monkeypatch.setattr(module, "backend", backend)
    with pytest.raises(RuntimeError) as exc:
        module.commit(path, state, {"scope_id": "r:a", "session_handle": {"session_id": "sid", "gateway_session_key": "key"}})
    assert isinstance(exc.value, module.SettledHistoryFailure) == recoverable


@pytest.mark.parametrize("plugin_loaded", [True, False])
def test_degraded_phase_requires_native_engine_after_restart(runtime, monkeypatch, plugin_loaded):
    from types import SimpleNamespace
    path, module, run = runtime
    run("prepare", scope_id="r:a")
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "http")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(path.parent / "state"))
    monkeypatch.setattr(module.gateway_recovery, "dedicated_container", lambda path, env: "dedicated")
    monkeypatch.setattr(module.gateway_recovery, "wait_gateway", lambda config, container: None)
    calls = []
    now = [0.0]
    monkeypatch.setattr(module.gateway_recovery.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(module.gateway_recovery.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    def docker(cmd, **kwargs):
        calls.append(cmd[1])
        if cmd[1] == "inspect":
            return SimpleNamespace(returncode=0, stdout="true", stderr="")
        engine = module.PLUGIN if plugin_loaded else "other"
        return SimpleNamespace(returncode=0, stdout=f"[gateway] http server listening (1 plugin: {engine}; 1s)", stderr="")
    monkeypatch.setattr(module.subprocess, "run", docker)
    if plugin_loaded:
        output = run("set_phase", phase="qa", recover_read_only=True, scope_id="r:a")["output"]
        assert output["read_only_verified"] and output["autoRecall"] and not output["autoCapture"]
    else:
        with pytest.raises(RuntimeError, match="did not confirm"):
            run("set_phase", phase="qa", recover_read_only=True, scope_id="r:a")
    assert calls[:2] == ["restart", "logs"]
    assert calls.count("restart") == 1

@pytest.mark.parametrize("rpc_result,archive", [("legacy_success", True), ("cli_error", False)])
def test_quarantined_compact_restores_only_gateway(runtime, monkeypatch, rpc_result, archive):
    from types import SimpleNamespace

    path, module, run = runtime
    run("prepare", scope_id="run:a")
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "http")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(path.parent / "state"))
    monkeypatch.setattr(module.gateway_recovery, "dedicated_container", lambda path, env: "sample-gateway")
    monkeypatch.setattr(module.gateway_recovery, "wait_gateway", lambda config, container: None)
    submitted, restarts, probes = [], [], []
    quarantined = False
    loaded = f"http server listening (1 plugin: {module.PLUGIN};"

    def docker(cmd, **kwargs):
        nonlocal quarantined
        assert "sample-gateway" in cmd
        if cmd[1] == "restart":
            restarts.append(cmd)
            quarantined = False
            return SimpleNamespace(returncode=0)
        if cmd[1] == "logs":
            text = loaded
            if quarantined:
                text = ("[og-memory] HTTP compact error: TimeoutError\n"
                        f"owner=plugin:{module.PLUGIN} failed during compact: empty transport response; "
                        "quarantining it for this process")
            return SimpleNamespace(returncode=0, stdout=text, stderr="")
        key = json.loads(cmd[cmd.index("--params") + 1])["key"]
        submitted.append(key)
        if key == "first":
            quarantined = True
            if rpc_result == "cli_error":
                raise module.subprocess.CalledProcessError(1, cmd)
        return SimpleNamespace(stdout=json.dumps({"key": key, "ok": True, "compacted": True}))

    def backend(base, url, body, identity, *, method, timeout):
        probes.append((url, identity, method))
        if not archive:
            raise TimeoutError()
        return {"session_id": "sid-first", "archives": [{"archive_id": "stored"}]}

    monkeypatch.setattr(module.subprocess, "run", docker)
    monkeypatch.setattr(module, "backend", backend)
    run("set_phase", phase="ingest")
    identity = json.loads(path.read_text())["identity"]

    def submit(key):
        return run("commit", scope_id="run:a", session_handle={
            "session_id": "sid-" + key, "gateway_session_key": key})

    expected = "observed" if archive else "unconfirmed"
    with pytest.raises(RuntimeError, match="archive=" + expected):
        submit("first")
    assert probes == [("/api/v1/sessions/sid-first/context", identity, "GET")]
    assert len(restarts) == 2  # Initial phase switch and one isolation recovery.
    assert submit("next")["operation"]["compact_completed"]
    assert submitted == ["first", "next"]
    assert run("set_phase", phase="qa", scope_id="run:a", recover_read_only=True)["output"]["read_only_verified"]


@pytest.mark.parametrize("log", [
    "[og-memory] HTTP compact error: TimeoutError",
    "owner=plugin:og-memory-context-engine failed during compact: quarantining it for this process",
    "[og-memory] HTTP compact error: TimeoutError\nowner=plugin:other failed during compact: "
    "quarantining it for this process",
])
def test_unconfirmed_quarantine_does_not_restart(log):
    load().recover_quarantined_compact(None, {}, "sid", log)
