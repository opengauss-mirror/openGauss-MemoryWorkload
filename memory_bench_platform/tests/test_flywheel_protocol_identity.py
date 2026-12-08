import pytest
from memory_bench_platform.deployment_context import implementation_digest
from memory_bench_platform.flywheel.snapshot import EXTRACTOR_VERSION
from test_deployment_context import context_fixture, native_protocol


def test_native_measurement_and_no_yaml_only_controls(tmp_path):
    context, *_ = context_fixture(tmp_path)
    p = native_protocol(context)
    assert p["measurement"]["timing_contract_version"] == "attempt/1"
    assert p["measurement"]["extractor_version"] == EXTRACTOR_VERSION
    assert p["controls_status"] == "unverified"


def test_classified_execution_sources(tmp_path):
    for name in ("reporter", "workflow", "judges", "profiling_run"):
        (tmp_path / (name + ".py")).write_text("v1")
    digest = implementation_digest(tmp_path)
    (tmp_path / "reporter.py").write_text("v2")
    assert implementation_digest(tmp_path) == digest
    for name in ("workflow", "judges", "profiling_run"):
        (tmp_path / (name + ".py")).write_text("v2")
        assert implementation_digest(tmp_path) != digest
        digest = implementation_digest(tmp_path)
    (tmp_path / "unclassified.py").touch()
    with pytest.raises(ValueError, match="unclassified"):
        implementation_digest(tmp_path)


def test_effective_controls_through_snapshot(tmp_path, monkeypatch):
    import json
    import yaml
    from flywheel_fixtures import native_run, put
    from test_deployment_config import fixture_config, load_deployment, resolve_groups
    from test_deployment_lifecycle import RecordingDocker, deploy
    from test_flywheel_compare import options
    from test_flywheel_schema import SHA
    from memory_bench_platform.deployment_context import (
        build_deployment_context, finalize_deployment_context, preflight_controls,
    )
    from memory_bench_platform.flywheel.compare import _controlled
    from memory_bench_platform.flywheel.snapshot import build_snapshot, control_gaps
    from memory_bench_platform.protocol import CaseRecord
    from memory_bench_platform.model_identity import ROLES
    from test_model_identity import CONTROL

    path, raw = fixture_config(tmp_path)
    raw["combinations"] = raw["combinations"][:1]
    policy = options(allow_unrevisioned_models=True).policy()
    raw["experiment"] = dict(state_policy="reset_each_run", comparison_policy=policy,
                             model_controls={role: dict(CONTROL.model_dump(), service=(
                                 "agent" if role == "agent_llm" else "memory")) for role in ROLES})
    raw["experiment"]["model_controls"]["memory_embedding"] = {
        k: v.replace("/llm/", "/embedding/") for k, v in CONTROL.model_dump().items()}
    path.write_text(yaml.safe_dump(raw))
    gaps = preflight_controls(load_deployment(path))
    assert {"hardware_profile", "reset_before_run", "state_probe", "resources/memory"} <= set(gaps)
    raw["hardware_profile"] = "arm-test"
    raw["shared_memory_instances"]["mem0-common"]["preparation"] = {
        key: dict(enabled=True, target="memory", command=[key])
        for key in ("state_probe", "reset_before_run")}
    for service in [raw["agents"]["claw"], raw["memories"]["mem0"]]:
        service["resources"] = dict(cpus=1, memory_mb=1024)
    path.write_text(yaml.safe_dump(raw))
    config = load_deployment(path)
    assert preflight_controls(config) == []
    docker = RecordingDocker()
    state = deploy(path, tmp_path, docker)
    group = resolve_groups(config)[0]
    combo = group.combinations[0]
    evidence = dict(provider="openai", model="model-v1", revision="r1", settings={"temperature": 0})
    monkeypatch.setattr(docker, "exec_json", lambda *a: dict(version="1", effective_parameters={"llm": evidence, "embedding": dict(evidence, model="bge")}))
    for k, v in dict(BASE_URL="https://api.deepseek.com", MODEL="deepseek-flash", API_KEY="never-export").items():
        monkeypatch.setenv("MEMORY_BENCH_JUDGE_" + k, v)
    context = build_deployment_context(state, config, group, combo, docker=docker,
        execution=dict(qa_concurrency=1, sample_concurrency=1, judge_concurrency=1),
        model_mode="real-model", declared_policy=policy)
    context["protocol"]["state"]["expected_digest"] = SHA
    context["preparation_result"].update(state_verified=True, state_digest=SHA)
    run = native_run(tmp_path)
    cases = [CaseRecord(**row) for row in json.loads((run/"records/cases.json").read_text())]
    put(run, "records/cases.json", [c.model_dump(mode="json") for c in cases])
    contract = json.loads((run/"records/run_contract.json").read_text())
    contract.update(selection={"benchmark_id":"locomo"}, judge_runtime={"prompt_template_text":"grade"})
    assert native_protocol(context, cases=cases, run_contract=contract)["controls_status"] == "unverified"
    protocol = native_protocol(context, cases=cases, run_contract=contract, declared_policy=policy)
    put(run, "records/deployment_context.json", context)
    finalize_deployment_context(run, execution_protocol=protocol)
    assert not _controlled(build_snapshot(run), policy)
    put(run, "records/step_attempts.json", json.loads((run/"records/step_results.json").read_text()))
    snapshot = build_snapshot(run)
    assert control_gaps(snapshot) == []
    assert _controlled(snapshot, policy)
    record = json.loads((run/"run.json").read_text())
    record.update(benchmark_version=None, benchmark_skill_version="0.1.0")
    put(run, "run.json", record)
    assert not _controlled(build_snapshot(run), policy)
    record["version_selection"] = {"benchmark": {"targets": [
        {"scope": "benchmark_tooling", "resolved_default": {"status": "no_official_release_tag_found"}}]}}
    put(run, "run.json", record)
    untagged = build_snapshot(run)
    assert untagged["fingerprint"]["workload"]["benchmark_version"] == "skill-0.1.0"
    assert _controlled(untagged, policy)
    assert not _controlled(snapshot, None)
    assert "never-export" not in json.dumps(snapshot)
    from memory_bench_platform.flywheel.baseline import _key
    from memory_bench_platform.protocol import ExecutionSpec
    from copy import deepcopy
    def key_for(ctx, **changes):
        result = native_protocol(ctx, cases=cases, run_contract=contract, declared_policy=policy, **changes)
        from memory_bench_platform.flywheel.schema import sha256_json
        return _key(dict(snapshot["fingerprint"]["workload"], protocol_sha256=sha256_json(result)))
    original = key_for(context)
    candidate = deepcopy(context)
    candidate["config_hashes"]["memory/adapter"] = "a" * 64
    assert key_for(candidate) == original
    candidate["config_hashes"]["agent_claw_common/adapter"] = "b" * 64
    assert key_for(candidate) != original
    assert key_for(context, execution=ExecutionSpec(qa_concurrency=4)) != original
    assert key_for(context, profiling={"mode": "required"}) != original
    assert key_for(context, execution=ExecutionSpec(qa_concurrency=3, fail_fast=True)) == original
    contract["judge_runtime"]["prompt_template_text"] = "grade differently"
    assert key_for(context) != original
    for section, key, reason in [("measurement", "timing_contract_version", "missing_timing_contract_version"),
                                 ("models", "memory_llm", "unverified_memory_llm"),
                                 ("resource_limits", "memory", "resources_unverified"),
                                 ("state", "expected_digest", "state_unverified")]:
        changed = deepcopy(snapshot)
        data = changed["protocol"][section]
        if section == "models":
            del data[key]
        elif section == "resource_limits":
            data[key]["cpus"] = None
        else:
            data[key] = None
        assert reason in control_gaps(changed)
        assert not _controlled(changed, policy)
