import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from memory_bench_platform.integration import build_run_contract, resolve_run_skill_bundle

AGENT = "deepseek-harness"
runtime = importlib.import_module("skills.agents.deepseek-harness.scripts.harness_runtime")
SKILL = Path(__file__).resolve().parents[1] / "skills" / "agents" / AGENT


@pytest.mark.parametrize("backend", ["ogmemory", "mem0"])
@pytest.mark.parametrize("benchmark", ["locomo", "longmemeval", "beam"])
def test_direct_contract(benchmark, backend):
    contract = build_run_contract(benchmark, AGENT, backend)
    assert contract["execution"]["requires_stateful_agent"] is False
    assert contract["agent_runtime"]["protocol_mode"] == "stateless_cli"
    assert contract["selection"]["memory_plugin_id"] is None


@pytest.mark.parametrize("benchmark", ["locomo", "longmemeval", "beam"])
def test_plugin_contract(benchmark, monkeypatch):
    backend, key = "ogmemory", "OGMEM_COMPOSE_TOKEN_BUDGET"
    monkeypatch.setenv(key, "17")
    contract = build_run_contract(benchmark, AGENT, backend, "agent_plugin")
    assert contract["selection"]["memory_plugin_id"] == f"{AGENT}-{backend}"
    assert contract["execution"]["requires_stateful_agent"] is False
    assert "recall_config" not in contract["memory_runtime"]
    assert contract["memory_plugin_runtime"]["package"]["name"].startswith("@")
    actions = contract["memory_plugin_runtime"]["actions"]
    assert {"before_agent", "after_agent", "finalize"} <= set(actions)
    assert "commit" not in actions and "wait_ready" not in actions


@pytest.mark.parametrize("capability", ["multi_turn", "stateful_session"])
def test_explicit_session_requirements_rejected_during_planning(capability, monkeypatch):
    from memory_bench_platform import integration

    loaded = integration.load_all_skills(integration.SKILLS_ROOT)
    benchmark = next(item for item in loaded["benchmarks"] if item.id == "locomo")
    benchmark.requirements["agent"] = {capability: True}
    monkeypatch.setattr(integration, "load_all_skills", lambda _: loaded)
    for mode in ("backend_direct", "agent_plugin"):
        with pytest.raises(ValueError, match="requires (stateful|multi_turn)"):
            resolve_run_skill_bundle("locomo", AGENT, "ogmemory", mode)


def test_unsupported_bindings():
    with pytest.raises(ValueError, match="no memory plugin"):
        resolve_run_skill_bundle("locomo", AGENT, "hindsight", "agent_plugin")
    with pytest.raises(ValueError, match="ogmemory, mem0"):
        resolve_run_skill_bundle("locomo", AGENT, "hindsight")
    with pytest.raises(ValueError, match="requires stateful"):
        resolve_run_skill_bundle("locomo", "hermes", "mem0")


@pytest.fixture
def runner(monkeypatch):
    spec = importlib.util.spec_from_file_location("harness_runner", SKILL / "scripts/run_task.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr("memory_bench_platform.versioning.metadata.version", lambda _: "0.2.1rc2")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dummy")
    monkeypatch.setenv("DEEPSEEK_MODEL", "test-model")
    return module


def test_missing_config_and_unsupported_input(runner, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    assert "DEEPSEEK_API_KEY" in runner.run({"messages": [{"role": "user", "content": "QA"}]})["error_message"]
    assert runner.run({"messages": []})["status"] == "failed"


@pytest.mark.parametrize("reason,text,ok", [
    ("completed", "Tea", True), ("completed", " ", False),
    ("max-tokens", "Te", False), ("error", "diagnostic", False),
])
def test_isolated_answer(runner, monkeypatch, reason, text, ok):
    monkeypatch.setattr(runtime, "plugin_adapter", lambda _: pytest.fail("Direct QA loaded a plugin"))
    homes = []

    class Harness:
        def __init__(self, **options):
            homes.append(Path(options["dsh_home"]))
            assert options["model"] == "test-model"
            assert options["profile"] == "sdk-minimal"
            assert options["env"]["DSH_SYSTEM_PROMPT"] == "QA rules"
            patch = yaml.safe_load(Path(options["patches"][0]).read_text())
            assert {"persistent-bash", "persistent-pwsh", "tool-fs"} <= {
                row["id"] for row in patch if row["disabled"]
            }

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def run(self, prompt):
            assert prompt == "Evidence and question"
            usage = {"inputTokens": 33, "outputTokens": 2}
            return SimpleNamespace(finish_reason=reason, final_response=text,
                                   events=[{"type": "assistant/message", "data": {"usage": usage}}])

    monkeypatch.setitem(sys.modules, "deepseek_harness", SimpleNamespace(DeepSeekHarness=Harness))
    for _ in range(2):
        result = runner.run({"system_prompt": "QA rules",
                             "messages": [{"role": "user", "content": "Evidence and question"}]})
        assert result["status"] == ("ok" if ok else "failed")
        assert result.get("agent_answer") == (text if ok else None)
        assert result["raw"]["usage"] == {
            "profile": "deepseek-harness-v1", "events": [{"inputTokens": 33, "outputTokens": 2}],
        }
    assert homes[0] != homes[1]
    assert all(not home.parent.exists() for home in homes)


def test_plugin_phase_and_receipt_checks(tmp_path):
    backend = "ogmemory"
    execute = importlib.import_module("skills.agents.deepseek-harness.scripts.plugin_lifecycle").execute

    plugin = f"{AGENT}-{backend}"
    context = dict(run_dir=str(tmp_path), run_id="r", memory_id=backend, agent_id=AGENT,
                   memory_plugin_id=plugin, memory_integration="agent_plugin")

    binding = runtime.load_binding(plugin)

    def call(action, **inputs):
        return execute(dict(runtime_context=context, action=action, inputs=inputs), binding)

    call("prepare", scope_id="r:one")
    call("set_phase", phase="ingest")
    meta = dict(scope_id="r:one", purpose="memory_qa", memory_plugin_id=plugin)
    agent = dict(metadata=meta, task_id="q1")
    with pytest.raises(ValueError, match="phase"):
        call("before_agent", agent_request=agent)
    recovered = call("set_phase", phase="qa", recover_read_only=True)
    assert recovered["read_only_verified"] is True
    before = call("before_agent", agent_request=agent)
    assert before == {}
    receipt = dict(action="recall", scope_id="r:one", task="q1",
                   status="verified", package=binding.runtime["package"])
    result = dict(status="ok", raw={"memory_receipt": receipt})
    proof = call("after_agent", agent_request=agent, agent_result=result)
    assert proof["qa_memory_status"] == "verified"
    for change in [{"task": "other"}, {"action": "ingest"}, {"scope_id": "r:two"}]:
        result["raw"]["memory_receipt"] = {**receipt, **change}
        with pytest.raises(ValueError, match="receipt"):
            call("after_agent", agent_request=agent, agent_result=result)
    call("prepare", scope_id="r:two")
    call("set_phase", phase="ingest")
    call("set_phase", phase="qa")
    with pytest.raises(ValueError, match="scope"):
        call("before_agent", agent_request=agent)
    call("finalize")
    with pytest.raises(ValueError, match="finished"):
        call("set_phase", phase="ingest")


@pytest.fixture
def native_package(tmp_path, monkeypatch):
    native = importlib.import_module("skills.memory_plugins.deepseek-harness-ogmemory.scripts.native_turn")

    folder = tmp_path / "@opengauss/ogmemory-dsh-plugin"
    folder.mkdir(parents=True)
    (folder / "index.js").touch()
    (folder / "package.json").write_text(json.dumps(
        dict(name="@opengauss/ogmemory-dsh-plugin", version="0.2.1", main="index.js")))
    monkeypatch.setenv("DSH_PLUGIN_NODE_MODULES", str(tmp_path))
    monkeypatch.setenv("OGMEM_API_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("OGMEM_API_KEY", "test-key")
    monkeypatch.setenv("DSH_ALLOW_DEV_PLUGIN", "true")
    monkeypatch.setattr("memory_bench_platform.versioning.metadata.version", lambda _: "0.2.1rc2")
    binding = runtime.load_binding("deepseek-harness-ogmemory")
    binding.runtime["package"]["sha256"] = native._plugin_digest(folder)
    monkeypatch.setattr(runtime, "load_binding", lambda _: binding)
    return native


def test_missing_recall_is_unverified(runner, monkeypatch, native_package):
    class NoPlugin:
        def __init__(self, **options):
            assert len(options["patches"]) == 2

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def run(self, text):
            return SimpleNamespace(finish_reason="completed", final_response="Tea", events=[])

    monkeypatch.setitem(sys.modules, "deepseek_harness", SimpleNamespace(DeepSeekHarness=NoPlugin))
    result = runner.run({"task_id": "q1", "messages": [{"role": "user", "content": "Question: drink?"}],
                         "metadata": {"memory_integration": "agent_plugin", "purpose": "memory_qa",
                                      "memory_plugin_id": "deepseek-harness-ogmemory", "scope_id": "r:one"}})
    assert result["agent_answer"] == "Tea"
    assert result["raw"]["memory_receipt"]["status"] == "unverified"


@pytest.mark.parametrize("phase, endpoint", [("ingest", "after_turn"), ("qa", "compose")])
@pytest.mark.parametrize("body, verified_phase", [
    ({}, None),
    ({"status": "failed"}, None),
    ({"status": "error"}, None),
    ({"ok": True, "status": "FAILED", "messages": []}, None),
    ({"ok": False, "messages": []}, None),
    ({"ok": True, "error": "rejected", "messages": []}, None),
    ({"ok": True, "accepted": False}, None),
    ({"ok": True, "request_status": "FAILED"}, None),
    ({"ok": True}, "ingest"),
    ({"messages": []}, "qa"),
    ({"messages": "invalid"}, None),
    ({"retrievedEvidence": ""}, "qa"),
    ({"retrievedEvidence": "evidence"}, "qa"),
])
def test_ogmemory_http_200_receipt(native_package, tmp_path, monkeypatch, phase, endpoint, body, verified_phase):
    import requests

    upstream = requests.Response()
    upstream.status_code = 200
    upstream._content = json.dumps(body).encode()
    monkeypatch.setattr(native_package.requests, "request", lambda *args, **kwargs: upstream)
    request = {"task_id": "turn", "metadata": {
        "memory_integration": "agent_plugin", "scope_id": "r:one",
        "purpose": f"memory_{phase}", "memory_plugin_id": "deepseek-harness-ogmemory",
    }}
    with runtime.native_turn(request, tmp_path) as turn:
        patches, env, receipt = turn.patches, turn.env, turn.receipt
        config = json.loads(Path(patches[0]).read_text())[0]["insert"][0]["config"]
        response = requests.post(
            config["baseUrl"] + "/api/v1/" + endpoint,
            json={"accountId": config["accountId"], "userId": config["userId"]},
            headers={"X-API-Key": env["OGMEM_DSH_API_KEY"]}, timeout=3,
        )
        assert response.status_code == 200 and response.json() == body
    assert receipt["status"] == ("verified" if phase == verified_phase else "unverified")


@pytest.mark.parametrize("endpoint,reason", [
    ("after_turn", "Unexpected oGMemory request for this phase"),
    ("compose", "oGMemory request identity mismatch"),
])
def test_qa_rejects_ogmemory_violation(native_package, tmp_path, endpoint, reason):
    import requests

    request = {"task_id": "q1", "metadata": {"memory_integration": "agent_plugin", "scope_id": "r:one",
                                            "purpose": "memory_qa", "memory_plugin_id": "deepseek-harness-ogmemory"}}
    with runtime.native_turn(request, tmp_path) as turn:
        patches, env, receipt = turn.patches, turn.env, turn.receipt
        patch = Path(patches[0]).read_text()
        assert "test-key" not in patch
        config = json.loads(patch)[0]["insert"][0]["config"]
        assert config["autoRecall"] and not config["autoCapture"]
        response = requests.post(config["baseUrl"] + "/api/v1/" + endpoint, json={},
                                 headers={"X-API-Key": env["OGMEM_DSH_API_KEY"]}, timeout=3)
        assert response.status_code == 403
    assert receipt["status"] == "violation" and receipt["reason"] == reason


def test_harness_lifecycle_entry_is_local_and_validates_binding(tmp_path):
    backend = "ogmemory"
    from memory_bench_platform.integration import run_json_script

    bundle = resolve_run_skill_bundle("locomo", AGENT, backend, "agent_plugin")
    folder = SKILL.parents[1] / "memory_plugins" / bundle.memory_plugin.id
    entry = (folder / bundle.memory_plugin.entry.runner).resolve()
    assert entry.is_relative_to(folder)
    context = dict(run_dir=str(tmp_path), run_id="r", memory_id=backend, agent_id=AGENT,
                   memory_plugin_id=bundle.memory_plugin.id, memory_integration="agent_plugin")
    request = {"runtime_context": context, "action": "prepare", "inputs": {"scope_id": "r:one"}}
    response = run_json_script(entry, stdin_payload=request)
    assert response["protocol_version"] == "memory-plugin/1"
    assert response["status"] == "ok" and response["state"] == "completed"
    assert response["operation"]["action"] == "prepare"
    assert response["output"]["phase"] == "prepared"
    assert response["metrics"] == response["artifacts"] == [] and response["error"] == {}
    request.update(action="set_phase", inputs={"phase": "qa"})
    assert run_json_script(entry, stdin_payload=request)["error"]["code"] == "HARNESS_PHASE"
    request.update(inputs={"phase": "ingest"})
    assert run_json_script(entry, stdin_payload=request)["status"] == "ok"
    meta = dict(scope_id="r:one", purpose="memory_ingest", memory_plugin_id=context["memory_plugin_id"])
    request.update(action="after_agent", inputs={"agent_request": {"metadata": meta},
                                                 "agent_result": {"status": "ok", "raw": {}}})
    assert run_json_script(entry, stdin_payload=request)["error"]["code"] == "HARNESS_RECEIPT"
    context["memory_id"] = "other"
    response = run_json_script(entry, stdin_payload=request)
    assert response["status"] == "failed"
    assert "binding" in response["error"]["message"]

    assert response["protocol_version"] == "memory-plugin/1"
    assert response["error"]["code"] == "HARNESS_CONFIGURATION"
    assert response["error"]["retryable"] is False
    assert {"type", "code", "category", "retryable", "message"} <= response["error"].keys()


def test_sdk_pin_and_version_override(runner, monkeypatch):
    from memory_bench_platform.versioning import build_version_selection

    agent = resolve_run_skill_bundle("locomo", AGENT, "mem0").agent
    monkeypatch.delenv("DSH_SDK_VERSION", raising=False)
    monkeypatch.setattr("memory_bench_platform.versioning.resolve_latest_release_tag",
                        lambda _: {"status": "no_official_release_tag_found"})
    assert agent.version_policy.default_selection == "latest_official_release_tag"
    assert "DSH_SDK_VERSION" in build_version_selection(agent)["targets"][0]["selection_error"]
    monkeypatch.setenv("DSH_SDK_VERSION", "0.2.1rc2")
    selected = build_version_selection(agent)
    target, = selected["targets"]
    assert selected["overridden"] and selected["overrides"] == {AGENT: "0.2.1rc2"}
    assert target["selected_by"] == "user_specified_official_version"
    assert target["actual_version"] == target["selected_version"] == "0.2.1rc2"
    override = build_version_selection(agent, overrides={AGENT: "0.2.1rc2"})
    assert override["targets"][0]["selected_by"] == "user_specified_official_version"
    rejected = build_version_selection(agent, overrides={AGENT: "0.3.0rc2"})
    assert "requested" in rejected["targets"][0]["selection_error"]
    monkeypatch.setattr("memory_bench_platform.versioning.metadata.version", lambda _: "0.3.0rc2")
    assert "installed" in build_version_selection(agent)["targets"][0]["selection_error"]
    response = runner.run({"messages": [{"role": "user", "content": "QA"}]})
    assert "installed 0.3.0rc2" in response["error_message"]


def test_plugin_requires_opt_in_and_matching_source(native_package, tmp_path, monkeypatch):
    binding = runtime.load_binding("deepseek-harness-ogmemory")
    monkeypatch.delenv("DSH_ALLOW_DEV_PLUGIN")
    with pytest.raises(ValueError, match="DSH_ALLOW_DEV_PLUGIN"):
        native_package.settings(binding)
    monkeypatch.setenv("DSH_ALLOW_DEV_PLUGIN", "true")
    (tmp_path / "@opengauss/ogmemory-dsh-plugin/index.js").write_text("// changed")
    with pytest.raises(ValueError, match="source commit"):
        native_package.settings(binding)


@pytest.mark.parametrize("selected,installed,reason", [
    (None, "0.2.1rc2", "No official release"),
    ("0.2.1rc2", "0.3.0rc2", "installed"),
    ("0.2.1rc2", None, "Install"),
    ("0.3.0rc2", "0.2.1rc2", "requested"),
])
def test_failed_sdk_selection_is_archived_before_execution(tmp_path, monkeypatch, selected, installed, reason):
    from memory_bench_platform import cli, versioning

    def version(name):
        if installed is None:
            raise versioning.metadata.PackageNotFoundError(name)
        return installed

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DSH_SDK_VERSION", raising=False)
    monkeypatch.setattr(versioning.metadata, "version", version)
    monkeypatch.setattr(versioning, "resolve_latest_release_tag", lambda _: {"status": "resolution_failed"})
    monkeypatch.setattr(cli, "build_benchmark_scenario", lambda *a, **kw: pytest.fail("unexpected execution"))
    args = ["run", "--benchmark", "locomo", "--agent", AGENT, "--memory-backend", "mem0",
            "--data-path", str(Path(__file__).parent / "fixtures/locomo_minimal.json"), "--run-id", "bad-sdk"]
    if selected:
        args.extend(["--version-override", f"{AGENT}={selected}"])
    with pytest.raises(ValueError, match=reason):
        cli.main(args)
    run = tmp_path / "runs/bad-sdk"
    record = json.loads((run / "run.json").read_text())
    versions = json.loads((run / "records/version_selection.json").read_text())
    assert record["status"] == "failed" and record["ended_at"]
    assert versions == record["version_selection"]
    assert versions["agent"]["default_selection"] == "latest_official_release_tag"
    target, = versions["agent"]["targets"]
    assert target["selected_version"] == selected and target["actual_version"] == installed
    assert reason in target["selection_error"]
    assert json.loads((run / "records/run_error.json").read_text())["phase"] == "version_selection"
    assert json.loads((run / "reports/summary.json").read_text())["case_total"] == 0


def test_qa_inputs_archived_without_secrets(monkeypatch):
    import hashlib

    monkeypatch.delenv("DEEPSEEK_MODEL", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "never-export")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://private.invalid")
    contract = build_run_contract("locomo", AGENT, "mem0")
    assert contract["agent_runtime"]["qa"] == {
        "model_id": "deepseek-v4-flash",
        "patch_sha256": hashlib.sha256((SKILL / "qa.patch.yml").read_bytes()).hexdigest(),
    }
    assert "never-export" not in json.dumps(contract) and "private.invalid" not in json.dumps(contract)
    for value in ("https://private.invalid", "sk-private"):
        monkeypatch.setenv("DEEPSEEK_MODEL", value)
        with pytest.raises(ValueError, match="public model ID"):
            build_run_contract("locomo", AGENT, "mem0")
