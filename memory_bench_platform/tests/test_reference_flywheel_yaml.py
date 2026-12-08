import json
import shutil
from pathlib import Path

import pytest
import yaml

from memory_bench_platform.deployment_config import load_deployment
from memory_bench_platform.deployment_context import preflight_controls
from memory_bench_platform.deployment_lifecycle import disposable_ogmemory
from memory_bench_platform.deployment_env import deployment_environment


@pytest.fixture
def reference(tmp_path):
    root = Path(__file__).resolve().parents[2]
    example = tmp_path / "examples/ogmemory-openclaw"
    example.mkdir(parents=True)
    (tmp_path / "memory_bench_platform").symlink_to(root / "memory_bench_platform")
    (example / "configs").symlink_to(root / "examples/ogmemory-openclaw/configs")
    path = example / "deployment-direct-flywheel.yaml"
    shutil.copy(root / "examples/ogmemory-openclaw" / path.name, path)
    (example / "small.json").write_text("[]")
    env = dict(DATA_PATH="small.json", MEMORY_PORT=8090, LLM_BASE_URL="https://api.deepseek.com",
               LLM_MODEL="deepseek-flash", LLM_API_KEY="private", DIRECT_GATEWAY_TOKEN="private",
               OPENGAUSS_IMAGE="db:1", MEMORY_IMAGE="memory:1", OPENCLAW_IMAGE="agent:1",
               EMBEDDING_CONTAINER="bge", EMBEDDING_MODEL="BAAI/bge-m3", EMBEDDING_DIMENSION=1024,
               OGMEM_API_KEY="private", DB_PASSWORD="private", EMBEDDING_BASE_URL="http://example:9181/v1",
               EMBEDDING_API_KEY="local")
    (example / ".env").write_text("".join(f"{k}={v}\n" for k,v in env.items()))
    return path


def test_reference_config(reference):
    config = load_deployment(reference)
    assert preflight_controls(config) == []
    assert disposable_ogmemory(config)
    runtime = config.memories["ogmemory"].config_files["runtime"]
    data = yaml.safe_load((reference.parent / runtime.source).read_text())
    assert data["memory"]["extraction"]["mode"] == "eager"
    assert runtime.parameters["extraction_mode"].pointer == "/memory/extraction/mode"
    combo, = config.combinations
    assert combo.memory_integration == "backend_direct"
    assert combo.preparation.reset_before_run.enabled and combo.preparation.state_probe.enabled
    assert not combo.preparation.warmup.enabled
    policy = config.experiment.comparison_policy
    assert policy["allow_unrevisioned_models"] and policy["min_coverage"] == 1
    assert policy["primary_metrics"] == ["step:memory:recall.p95_ms"]
    assert set(policy["required_metrics"]) == {"step:memory:recall.p95_ms", "step:memory:flush.p95_ms"}
    for svc in (config.agents["claw"], config.memories["ogmemory"]):
        assert svc.config_files["runtime"].parameters
        assert "effective_parameters" in svc.verify.command[-1]
        assert "effective_parameters:{}" not in svc.verify.command[-1]


def test_misplaced_preparation_and_missing_limits(reference):
    raw = yaml.safe_load(reference.read_text())
    del raw["vectors"]["database"]["resources"]
    reference.write_text(yaml.safe_dump(raw))
    assert "resources/vector" in preflight_controls(load_deployment(reference))
    raw["memories"]["ogmemory"]["preparation"] = raw["combinations"][0].pop("preparation")
    reference.write_text(yaml.safe_dump(raw))
    with pytest.raises(ValueError):
        load_deployment(reference)


@pytest.mark.parametrize("empty", [False, True])
def test_owned_reference_lifecycle(reference, tmp_path, monkeypatch, empty):
    from test_deployment_lifecycle import RecordingDocker
    from test_deployment_run import _successful_native
    from memory_bench_platform import profiling_experiment as experiment, deployment_run

    events = []
    contexts = []
    class Docker(RecordingDocker):
        def tei_identity(self, container, endpoint):
            return {"weights":"a"*64}

        def info(self):
            return dict(NCPU=64, MemTotal=128 * 1024**3)

        def compose_up(self, *args, **kwargs):
            events.append("up")
            super().compose_up(*args, **kwargs)

        def compose_down(self, *args):
            events.append("down")
            super().compose_down(*args)

        def exec_json(self, container, command, **kwargs):
            if command[-1].endswith("_logical_state.py"):
                events.append("reset" if "reset_" in command[-1] else "probe")
                return dict(ok=True, state_digest="a"*64)
            spec = self.specs[container]
            agent = command[0] == "node"
            llm = dict(provider="openai", model="deepseek-flash", hosted=True,
                       revision=None, settings={"max_tokens": 16384})
            params = dict(llm=llm, primary="bench/deepseek-flash") if agent else dict(
                llm=llm, embedding=dict(llm, model="BAAI/bge-m3", revision=None, hosted=False, settings={"endpoint":"http://example:9181/v1"}),
                workers=1, max_tokens=16384, extraction_mode="eager")
            return dict(version="2026.6.9" if agent else "http-health/1",
                        effective_parameters={} if empty else params,
                        endpoints=spec["environment"], reachable={k:True for k in spec.get("depends_on",{})})

    def native(*args, **kwargs):
        events.append("run")
        argv = args[0]
        run = kwargs["cwd"] / "runs" / argv[argv.index("--run-id") + 1]
        contexts.append(json.loads((run / "records/deployment_context.json").read_text()))
        return _successful_native(*args, **kwargs)
    monkeypatch.setattr(experiment, "run_deployment",
                        lambda *a, **kw: deployment_run.run_deployment(*a, invoke=native, **kw))
    with deployment_environment(reference):
        if empty:
            with pytest.raises(RuntimeError, match="parameter changed"):
                experiment.run_experiment(reference, None, tmp_path, Docker())
            assert "run" not in events
            return
        for budget in ("128000", "64000"):
            monkeypatch.setenv("OGMEM_COMPOSE_TOKEN_BUDGET", budget)
            result = experiment.run_experiment(reference, None, tmp_path, Docker())
            assert result.status == "completed"
            assert (result.archive_dir / "experiment.json").is_file()
    assert events == ["up", "reset", "probe", "probe", "run", "probe", "down"] * 2
    a, b = contexts
    assert a["declared_policy_sha256"] == b["declared_policy_sha256"]
    assert a["protocol"] == b["protocol"]
    assert a["config_hashes"].pop("memory/adapter-env") != b["config_hashes"].pop("memory/adapter-env")
    assert a["config_hashes"] == b["config_hashes"]


def test_tei_revision_comes_from_served_weights():
    from memory_bench_platform.deployment_docker import DockerClient
    docker = DockerClient()
    info = {"Id":"b"*64, "Config":{"Cmd":["--model-id","/opt/models/bge-m3","--port","9181"]},
            "Image":"sha256:"+"f"*64, "HostConfig":{"NanoCpus":1000000000,"Memory":1000000000},
            "State":{"Health":{"Status":"healthy"}}, "NetworkSettings":{"Ports":{
                "9181/tcp":[{"HostIp":"172.17.0.1","HostPort":"19181"}]}}}
    docker.inspect = lambda name: info
    docker._run = lambda args: "d"*64 + "  /opt/models/bge-m3/pytorch_model.bin"
    assert docker.tei_identity("bge", "http://172.17.0.1:19181/v1")["weights"] == "d"*64
    with pytest.raises(ValueError):
        docker.tei_identity("bge", "http://172.17.0.1:19180/v1")


def test_embedding_may_not_reuse_llm_observations(reference):
    raw = yaml.safe_load(reference.read_text())
    controls = raw["experiment"]["model_controls"]
    controls["memory_embedding"] = dict(controls["memory_llm"])
    reference.write_text(yaml.safe_dump(raw))
    assert "selector/memory_embedding" in preflight_controls(load_deployment(reference))
