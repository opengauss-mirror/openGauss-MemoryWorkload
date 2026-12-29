"""Exercise the shipped Harness experiment files without contacting external services."""
import json
import shutil
from pathlib import Path

import pytest

from memory_bench_platform import cli, deployment_docker, deployment_run, profiling_experiment
from memory_bench_platform.deployment_config import load_deployment
from test_deployment_lifecycle import RecordingDocker
from test_deployment_run import _successful_native


class HarnessDocker(RecordingDocker):
    def exec_json(self, container, command, **kwargs):
        spec = self.specs[container]
        return {"version": "http-health/1", "endpoints": spec["environment"],
                "reachable": {"vector": True}, "effective_parameters": {}}


def example(tmp_path, monkeypatch, backend):
    root = Path(__file__).resolve().parents[2] / "examples"
    for name in ("DSH_SDK_VERSION", "DSH_OGMEMORY_DEPLOYMENT", "DSH_OGMEMORY_MODE",
                 "DSH_MEM0_DEPLOYMENT", "DSH_MEM0_MODE"):
        monkeypatch.delenv(name, raising=False)
    directory = tmp_path / (backend + "-deepseek-harness")
    shutil.copytree(root / directory.name, directory, ignore=shutil.ignore_patterns(".env", ".memory-bench", "runs"))
    configs = Path(backend + "-openclaw") / "configs"
    if backend == "ogmemory":
        shutil.copytree(root / configs, tmp_path / configs)
    shutil.copyfile(directory / ".env.example", directory / ".env")
    monkeypatch.setenv("DATA_PATH", str(Path(__file__).parent / "fixtures/locomo_minimal.json"))
    monkeypatch.setenv("BENCHMARK_ID", "locomo")
    monkeypatch.setenv("MEMORY_PORT", "8097")
    monkeypatch.setenv("DEEPSEEK_MODEL", "harness-test-model")
    return directory


@pytest.mark.parametrize("backend,mode", [("ogmemory", "backend_direct"), ("ogmemory", "agent_plugin"),
                                          ("mem0", "backend_direct"), ("mem0", "agent_plugin")])
def test_harness_experiment(tmp_path, monkeypatch, backend, mode):
    directory = example(tmp_path, monkeypatch, backend)
    docker = HarnessDocker()
    monkeypatch.setattr(deployment_docker, "DockerClient", lambda: docker)
    monkeypatch.chdir(tmp_path)
    seen = []

    def invoke(argv, *, env, cwd):
        run = cwd / "runs" / argv[argv.index("--run-id") + 1]
        context = json.loads((run / "records/deployment_context.json").read_text())
        model = context["protocol"]["models"]["agent_llm"]
        assert model["model_id"] == "harness-test-model" and model["status"] == "unverified"
        assert model["revision"] is None
        assert "harness/qa-patch" in context["config_hashes"]
        seen.append((argv, env))
        return _successful_native(argv, env=env, cwd=cwd)

    def run(*args, **kwargs):
        return deployment_run.run_deployment(*args, invoke=invoke, **kwargs)

    monkeypatch.setattr(profiling_experiment, "run_deployment", run)
    filename = "experiment-direct.yaml" if mode == "backend_direct" else "experiment.yaml"
    cli.main(["experiment", "--config", str(directory / filename)])
    [(argv, env)] = seen
    assert argv[argv.index("--agent") + 1] == "deepseek-harness"
    assert argv[argv.index("--memory-integration") + 1] == mode
    assert argv[argv.index("--memory-backend") + 1] == backend
    assert env["DEEPSEEK_MODEL"] == "harness-test-model"
    assert env["DSH_SDK_VERSION"] == "0.2.1rc2"
    if backend == "ogmemory":
        assert env["OGMEM_API_URL"] == "http://127.0.0.1:28097"
    else:
        assert env["MEM0_API_URL"] == "http://127.0.0.1:28000"
    assert not any("_agent_" in name for name in docker.containers)
    assert docker.removed_projects and not docker.projects


@pytest.mark.parametrize("old,new,reason", [
    ("endpoint_env: MEM0_API_URL", "endpoint_env: BAD_URL", "endpoint_env=MEM0_API_URL"),
    ("skill: deepseek-harness", "skill: openclaw", "process skill"),
    ("placement: host", "placement: host\n    container_port: 9000", "only skill"),
])
def test_invalid_host_agent(tmp_path, monkeypatch, old, new, reason):
    path = example(tmp_path, monkeypatch, "mem0") / "deployment.yaml"
    monkeypatch.setenv("DSH_MEM0_MODE", "agent_plugin")
    path.write_text(path.read_text().replace(old, new))
    with pytest.raises(ValueError, match=reason):
        load_deployment(path)


def test_host_agent_and_private_mem0_config(tmp_path, monkeypatch):
    from memory_bench_platform.deployment_config import resolve_groups
    from memory_bench_platform.deployment_config_files import prepare_instance_configs
    from memory_bench_platform.deployment_env import deployment_environment

    path = example(tmp_path, monkeypatch, "mem0") / "deployment.yaml"
    monkeypatch.setenv("LLM_API_KEY", "dummy-model-key")
    monkeypatch.setenv("EMBEDDING_API_KEY", "dummy-embedding-key")
    with deployment_environment(path):
        group, = resolve_groups(load_deployment(path))
        mounts = prepare_instance_configs(group, tmp_path / "generated")
    service = group.memory_template
    assert list(service.healthcheck[1:]) == list(service.verify.command)
    assert set(mounts) == {"memory"}
    config = Path(mounts["memory"][0]["source"])
    import yaml
    assert yaml.safe_load(config.read_text())["llm"]["config"]["max_tokens"] == 8192
    assert config.stat().st_mode & 0o777 == 0o600
    assert "dummy-model-key" in config.read_text() and "dummy-embedding-key" in config.read_text()


@pytest.mark.parametrize("backend", ["ogmemory", "mem0"])
def test_experiments_share_service_configuration(tmp_path, monkeypatch, backend):
    from memory_bench_platform.experiment_config import configured_command

    directory = example(tmp_path, monkeypatch, backend)
    configs = []
    for filename, suffix, mode in [("experiment.yaml", "plugin", "agent_plugin"),
                                   ("experiment-direct.yaml", "direct", "backend_direct")]:
        with configured_command(directory / filename, "experiment") as argv:
            assert Path(argv[-1]) == directory / "deployment.yaml"
            config = load_deployment(Path(argv[-1]))
            assert config.name == backend + "-harness-" + suffix
            service = config.memories[backend]
            assert list(service.healthcheck[1:]) == list(service.verify.command)
            assert config.combinations[0].memory_integration == mode
            configs.append(config.model_dump(exclude={"name": True, "combinations": {0: {"memory_integration"}}}))
    assert configs[0] == configs[1]


def test_qa_model_and_patch_are_fixed_conditions(tmp_path, monkeypatch):
    from memory_bench_platform import deployment_context as context
    from memory_bench_platform.deployment_config import resolve_groups
    from memory_bench_platform.deployment_env import deployment_environment
    from memory_bench_platform.deployment_lifecycle import deploy
    from test_deployment_context import native_protocol

    path = example(tmp_path, monkeypatch, "mem0") / "deployment.yaml"
    with deployment_environment(path):
        state = deploy(path, tmp_path, HarnessDocker())
        config = load_deployment(path)
        group, = resolve_groups(config)
    skills = tmp_path / "skills"
    for item in ("agents/deepseek-harness", "memories/mem0"):
        shutil.copytree(context.SKILLS_ROOT / item, skills / item)
    monkeypatch.setattr(context, "SKILLS_ROOT", skills)

    def fingerprint(model=None):
        env = {"DEEPSEEK_BASE_URL": "https://private.invalid", "DEEPSEEK_API_KEY": "never-export"}
        if model is not None:
            env["DEEPSEEK_MODEL"] = model
        data = context.build_deployment_context(
            state, config, group, group.combinations[0], child_env=env, model_mode="real-model",
            declared_policy=None, execution={"sample_concurrency": 1, "qa_concurrency": 1, "judge_concurrency": 1})
        assert "never-export" not in json.dumps(data) and "private.invalid" not in json.dumps(data)
        assert data["protocol"]["models"]["agent_llm"]["model_id"] == (model or "deepseek-v4-flash")
        return native_protocol(data)["measurement"]["configuration_sha256"]

    original = fingerprint()
    assert original == fingerprint("") == fingerprint("deepseek-v4-flash")
    changed = fingerprint("another-model")
    patch = skills / "agents/deepseek-harness/qa.patch.yml"
    patch.write_text(patch.read_text().replace("disabled: true", "disabled: false"))
    assert len({original, changed, fingerprint()}) == 3

    manifest = patch.with_name("manifest.yaml")
    manifest.write_text(manifest.read_text().replace(", patch: qa.patch.yml", ""))
    patch.unlink()
    assert fingerprint() != fingerprint("another-model")


def test_service_fingerprint_requires_declared_values():
    from memory_bench_platform.deployment_config import Service

    with pytest.raises(ValueError, match="fingerprint_env"):
        Service(fingerprint_env=["MISSING"])
    with pytest.raises(ValueError, match="fingerprint_env"):
        Service(fingerprint_env=["THREADS"], environment={"THREADS": "4"}, environment_from={"THREADS": "OTHER"})
