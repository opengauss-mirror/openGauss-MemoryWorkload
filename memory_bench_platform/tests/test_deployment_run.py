import json

import pytest
import yaml

from memory_bench_platform.deployment_lifecycle import deploy
from memory_bench_platform.deployment_run import run_deployment
from memory_bench_platform.deployment_store import DeploymentStore
from test_deployment_config import fixture_config
from test_deployment_lifecycle import RecordingDocker
from test_deployment_compose import pooled_fixture


@pytest.mark.parametrize('shared', [True, False])
def test_run_deployment_routes_each_combination_and_summarizes(tmp_path, monkeypatch, shared):
    path, raw = fixture_config(tmp_path)
    raw["combinations"][0]["preparation"] = {
        "warmup": {"enabled": True, "target": "agent", "command": ["warmup"]},
    }
    from memory_bench_platform import deployment_run
    if not shared:
        raw.pop("shared_memory_instances")
        for combination in raw["combinations"]:
            combination.pop("memory_instance")
            combination["memory"] = "mem0"
    directories = []
    monkeypatch.setattr(deployment_run, "_configure_memory_usage",
                        lambda env, memory, state, group, directory: directories.append(directory))
    path.write_text(yaml.safe_dump(raw))
    docker = RecordingDocker()
    deploy(path, tmp_path, docker)
    monkeypatch.setenv("MEMORY_URL", "http://wrong.invalid")
    seen = []

    def invoke(argv, *, env, cwd):
        seen.append((argv, env.copy(), cwd))
        return 0

    rc = run_deployment("suite", tmp_path, None, docker, invoke, owned_experiment=True)
    assert rc == 0
    assert directories == ([] if shared else [DeploymentStore(tmp_path).directory("suite")] * 2)
    lock = DeploymentStore(tmp_path)
    lock.acquire_lock("suite")
    lock.release_lock("suite")
    assert len(seen) == 2
    assert all("--sample-concurrency" not in argv and "--qa-concurrency" not in argv
               and "--judge-concurrency" not in argv for argv, _, _ in seen)
    assert seen[0][1]["MEMORY_URL"] == "http://127.0.0.1:28080"
    assert seen[0][1]["SERVICE_URL"] == "http://127.0.0.1:28080"
    assert "WORKER_URL" not in seen[0][1]
    assert seen[1][1]["WORKER_URL"] == "http://127.0.0.1:28080"
    assert "SERVICE_URL" not in seen[1][1]
    summaries = list((tmp_path / "runs").glob("suite-*/suite_summary.json"))
    assert len(summaries) == 1
    assert len(json.loads(summaries[0].read_text())["combinations"]) == 2


@pytest.mark.parametrize("benchmark", ["locomo", "longmemeval"])
def test_deployment_run_forwards_concurrency_per_combination(tmp_path, benchmark):
    path, raw = fixture_config(tmp_path)
    direct, plugin = raw["combinations"]
    direct["memory_integration"] = "backend_direct"
    direct["benchmark"] = benchmark
    direct["execution"] = {"sample_concurrency": 2, "qa_concurrency": 4, "judge_concurrency": 3}
    plugin["execution"] = {"judge_concurrency": 2}
    path.write_text(yaml.safe_dump(raw))

    docker = RecordingDocker()
    deploy(path, tmp_path, docker)
    seen = []

    def invoke(argv, *, env, cwd):
        assert "MEMORY_BENCH_DEPLOYED_SAMPLE_GATEWAYS" not in env
        seen.append(argv)
        return 0

    assert run_deployment("suite", tmp_path, None, docker, invoke) == 0
    assert len(seen) == 2
    assert seen[0][-6:] == ["--sample-concurrency", "2", "--qa-concurrency", "4", "--judge-concurrency", "3"]
    assert "--sample-concurrency" not in seen[1]
    assert "--qa-concurrency" not in seen[1]
    assert seen[1][-2:] == ["--judge-concurrency", "2"]


def test_deployment_run_forwards_profile_to_each_child(tmp_path):
    path, raw = fixture_config(tmp_path)
    path.write_text(yaml.safe_dump(raw))
    profile = tmp_path / "profile.yaml"
    profile.write_text(yaml.safe_dump({"schema": "profiling/1", "targets": ["memory"]}))
    docker = RecordingDocker()
    deploy(path, tmp_path, docker)
    seen = []
    run_deployment("suite", tmp_path, None, docker,
        lambda argv, *, env, cwd: seen.append((argv, env)) or 0, profiling_config=profile)
    assert len(seen) == 2
    assert all(argv[-2:] == ["--profiling-config", str(profile)] for argv, _ in seen)
    assert all(len(json.loads(env["MEMORY_BENCH_PROFILE_TARGETS"])) == 1 for _, env in seen)


def test_deployment_drift_blocks_profiled_child(tmp_path):
    path, raw = fixture_config(tmp_path)
    path.write_text(yaml.safe_dump(raw))
    profile = tmp_path / "profile.yaml"
    profile.write_text(yaml.safe_dump({"schema": "profiling/1", "targets": ["memory"]}))
    docker = RecordingDocker()
    state = deploy(path, tmp_path, docker)
    container = next(iter(state.restart_counts))
    docker.containers[container]["RestartCount"] = 1
    seen = []
    with pytest.raises(ValueError, match="not ready"):
        run_deployment("suite", tmp_path, None, docker,
                       lambda argv, *, env, cwd: seen.append(argv) or 0,
                       profiling_config=profile)
    assert seen == []


def test_shared_second_agent_warmup_targets_its_own_container(tmp_path):
    path, raw = fixture_config(tmp_path)
    raw["combinations"][1]["preparation"] = {"warmup": {"enabled": True, "target": "agent", "command": ["warmup"]}}
    path.write_text(yaml.safe_dump(raw))
    docker = RecordingDocker()
    deploy(path, tmp_path, docker)
    docker.exec_calls.clear()
    assert run_deployment("suite", tmp_path, "worker-common", docker,
                          lambda argv, *, env, cwd: 0) == 0
    warmup_calls = [container for container, command in docker.exec_calls if command == ["warmup"]]
    assert len(warmup_calls) == 1
    assert warmup_calls[0].endswith("agent_worker_common")


def test_pooled_run_uses_pool_url_and_detects_restart(tmp_path, monkeypatch):
    path, _ = pooled_fixture(tmp_path)
    upstreams = [f"http://agent_claw_common_{n}:8080" for n in range(1, 4)]
    monkeypatch.setattr("memory_bench_platform.deployment_lifecycle._pool_status",
                        lambda url: {"upstreams": upstreams, "assignments": {}, "request_counts": {}})
    docker = RecordingDocker()
    state = deploy(path, tmp_path, docker)
    seen = []
    released = []
    release_lock = DeploymentStore.release_lock

    def record_release(store, name):
        released.append(name)
        release_lock(store, name)

    monkeypatch.setattr(DeploymentStore, "release_lock", record_release)

    def invoke(argv, *, env, cwd):
        seen.append(env.copy())
        return 0

    assert run_deployment("suite", tmp_path, "claw-common", docker, invoke) == 0
    assert seen[0]["OPENCLAW_GATEWAY_URL"] == "http://127.0.0.1:49789"
    assert seen[0]["OPENCLAW_TRANSPORT"] == "http"
    assert seen[0]["OPENCLAW_POOL_ENABLED"] == "1"
    assert seen[0]["OPENCLAW_POOL_ROUTE_PREFIX"].endswith(":claw-common")
    assert released == ["suite"]

    cid = state.containers[next(iter(state.projects))]["gateway_pool_claw_common"]

    def restart(argv, *, env, cwd):
        docker.containers[cid]["RestartCount"] = 1
        return 0

    assert run_deployment("suite", tmp_path, "claw-common", docker, restart) == 1


def test_pooled_run_imports_cannot_override_mandatory_routing(tmp_path, monkeypatch):
    path, raw = pooled_fixture(tmp_path)
    raw["agents"]["claw"]["client"]["environment_from"] = {
        "OPENCLAW_POOL_ENABLED": "HOST_POOL_ENABLED", "OPENCLAW_TRANSPORT": "HOST_TRANSPORT",
        "OPENCLAW_GATEWAY_URL": "HOST_GATEWAY_URL"}
    path.write_text(yaml.safe_dump(raw))
    monkeypatch.setenv("HOST_POOL_ENABLED", "0")
    monkeypatch.setenv("HOST_TRANSPORT", "cli")
    monkeypatch.setenv("HOST_GATEWAY_URL", "http://wrong.invalid")
    upstreams = [f"http://agent_claw_common_{n}:8080" for n in range(1, 4)]
    monkeypatch.setattr("memory_bench_platform.deployment_lifecycle._pool_status",
                        lambda url: {"upstreams": upstreams, "assignments": {}, "request_counts": {}})
    docker = RecordingDocker()
    deploy(path, tmp_path, docker)
    seen = []
    assert run_deployment("suite", tmp_path, "claw-common", docker,
                          lambda argv, *, env, cwd: seen.append(env.copy()) or 0) == 0
    assert seen[0]["OPENCLAW_POOL_ENABLED"] == "1"
    assert seen[0]["OPENCLAW_TRANSPORT"] == "http"
    assert seen[0]["OPENCLAW_GATEWAY_URL"] == "http://127.0.0.1:49789"


def test_owned_proxy_audit_uses_memory_mount_and_respects_explicit_source(tmp_path):
    from types import SimpleNamespace

    from memory_bench_platform.deployment_config import Mount
    from memory_bench_platform.deployment_run import _configure_memory_usage
    memory = SimpleNamespace(skill="jiuwenmemory", model_proxy=None, state_mounts=[
        Mount(target="/data"),
        Mount(target="/tmp/workload-usage", host_visible=True, token_proxy_audit=True),
    ])
    group = SimpleNamespace(project_key="jiuwen")
    env = {}
    _configure_memory_usage(env, memory, None, group, tmp_path)
    assert env["MEMORY_BENCH_MEMORY_TOKEN_SOURCE"] == "model_proxy"
    assert env["MEMORY_BENCH_TOKEN_PROXY_EXCLUSIVE"] == "1"
    assert env["MEMORY_BENCH_TOKEN_PROXY_AUDIT_DIR"] == str(
        tmp_path / "jiuwen/state/memory/1/audit"
    )

    for explicit in ({"MEMORY_BENCH_MEMORY_TOKEN_SOURCE": "native"},
                     {"MEMORY_BENCH_TOKEN_USAGE": "0"}):
        options = explicit.copy()
        _configure_memory_usage(options, memory, None, group, tmp_path)
        assert options == explicit
