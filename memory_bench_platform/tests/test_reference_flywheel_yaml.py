import base64
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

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
    verify = config.memories["ogmemory"].verify.command[-1]
    for field in ("max_batch_tokens", "max_batch_requests", "max_client_batch_size",
                  "max_concurrent_requests", "max_input_length", "auto_truncate", "tokenization_workers"):
        assert f'"{field}"' in verify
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


@pytest.mark.parametrize("scenario", ["normal", "empty", "weights", "model_config", "image", "cpus", "memory",
                                      "no_memory", "no_cpus", "container_id", "started_at", "repeat", "log_error",
                                      "file_changed", "launch_and_file_error"])
def test_owned_reference_lifecycle(reference, tmp_path, monkeypatch, scenario, tei):
    empty = scenario == "empty"
    from test_deployment_lifecycle import RecordingDocker
    from test_deployment_run import _successful_native
    from memory_bench_platform import profiling_experiment as experiment, deployment_run

    events = []
    contexts = []
    proof = dict(weights="a"*64, model_config="d"*64, image="sha256:"+"b"*64, cpus=1000000000,
                 memory=1024**3, container_id="e"*64, started_at="2026-12-08T04:02:45Z")
    failed_logs = []

    class Docker(RecordingDocker):
        def tei_identity(self, container, endpoint, *, require_limits=True):
            if scenario in ("file_changed", "launch_and_file_error"):
                if "run" in events:
                    tei.times[tei.root + "tokenizer.json"] = "1800000000.000000000"
                return tei.docker.tei_identity(container, tei.endpoint, require_limits=require_limits)
            if scenario == "normal":
                number = events.count("up")
                return proof | dict(container_id=str(number)*64, started_at=f"2026-12-08T04:02:0{number}Z")
            if scenario in ("no_memory", "no_cpus") and "run" in events:
                assert not require_limits
                return proof | {scenario.removeprefix("no_"): 0}
            if scenario in proof and "run" in events:
                return proof | {scenario: 2 * 1024**3 if scenario in ("cpus", "memory") else "c"*64}
            return proof.copy()

        def container_logs(self, cid):
            events.append("logs")
            if scenario == "log_error" and not failed_logs:
                failed_logs.append(cid)
                raise TimeoutError
            return f"round {events.count('up')}"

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
        if scenario == "launch_and_file_error":
            raise OSError("launch failed")
        rc = _successful_native(*args, **kwargs)
        return 1 if scenario == "repeat" and len(contexts) == 1 else rc
    monkeypatch.setattr(experiment, "run_deployment",
                        lambda *a, **kw: deployment_run.run_deployment(*a, invoke=native, **kw))
    with deployment_environment(reference):
        if empty:
            with pytest.raises(RuntimeError, match="parameter changed"):
                experiment.run_experiment(reference, None, tmp_path, Docker())
            assert "run" not in events
            return
        if scenario == "launch_and_file_error":
            with pytest.raises(ValueError, match="unverified_embedding_weights"):
                experiment.run_experiment(reference, None, tmp_path, Docker())
            summary, = (tmp_path / "runs").glob("*/suite_summary.json")
            row, = json.loads(summary.read_text())["combinations"]
            assert row["reason"] == "native_launch_failed"
            assert row["tei_runtime"]["after"]["error"] == "unverified_embedding_weights"
            return
        if scenario == "file_changed":
            result = experiment.run_experiment(reference, None, tmp_path, Docker())
            row, = json.loads((result.suite_dir / "suite_summary.json").read_text())["combinations"]
            assert result.status == "failed" and row["failure_kind"] == "system_failure"
            assert row["reason"] == "unverified_embedding_weights"
            assert row["tei_runtime"]["after"]["error"] == row["reason"]
            assert not row["experiment_evidence"]["state_verified"]
            return
        if scenario in proof or scenario in ("no_memory", "no_cpus"):
            result = experiment.run_experiment(reference, None, tmp_path, Docker())
            assert result.status == "failed"
            row, = json.loads((result.suite_dir / "suite_summary.json").read_text())["combinations"]
            assert row["reason"] == "embedding_runtime_changed"
            assert row["failure_kind"] == "system_failure"
            assert not row["experiment_evidence"]["state_verified"]
            assert row["tei_runtime"]["before"] == proof
            field = scenario.removeprefix("no_")
            assert row["tei_runtime"]["after"][field] != proof[field]
            if scenario.startswith("no_"):
                assert row["tei_runtime"]["after"][field] == 0
            return
        if scenario in ("repeat", "log_error"):
            result = experiment.run_experiment(reference, None, tmp_path, Docker(), repeat=2)
            assert result.status == ("failed" if scenario == "repeat" else "completed")
            assert [e for e in events if e in ("up", "logs", "down")] == ["up", "logs", "logs", "logs", "down"] * 2
            for number in (1, 2):
                logs = list((result.archive_dir / f"round-{number}").glob("*.log"))
                if scenario == "log_error" and number == 1:
                    steps = json.loads((result.archive_dir / "experiment.json").read_text())["steps"]
                    step, = [s for s in steps if s["step"] == "logs" and s["round"] == number]
                    failure, = step["failed_services"]
                    assert step["state"] == "unavailable" and failure["error_type"] == "TimeoutError"
                    assert failed_logs[0].endswith("_" + failure["service"])
                    assert not (result.archive_dir / "round-1" / f"{failure['group']}-{failure['service']}.log").exists()
                    assert len(logs) == 2
                else:
                    assert len(logs) == 3
                assert all(p.read_text() == f"round {number}" and p.stat().st_mode & 0o777 == 0o600 for p in logs)
            return
        for budget in ("128000", "64000"):
            monkeypatch.setenv("OGMEM_COMPOSE_TOKEN_BUDGET", budget)
            result = experiment.run_experiment(reference, None, tmp_path, Docker())
            assert result.status == "completed"
            assert (result.archive_dir / "experiment.json").is_file()
            assert len(list(result.archive_dir.glob("*.log"))) == 3
    assert [e for e in events if e != "logs"] == ["up", "reset", "probe", "probe", "run", "probe", "down"] * 2
    a, b = contexts
    assert a["declared_policy_sha256"] == b["declared_policy_sha256"]
    assert a["protocol"] == b["protocol"]
    assert a["config_hashes"].pop("memory/adapter-env") != b["config_hashes"].pop("memory/adapter-env")
    assert a["config_hashes"] == b["config_hashes"]


@pytest.fixture
def tei():
    from memory_bench_platform.deployment_docker import DockerClient
    docker = DockerClient()
    info = {"Id":"b"*64, "Config":{"Cmd":["--model-id","/opt/models/bge-m3","--port","9181"]},
            "Image":"sha256:"+"f"*64, "HostConfig":{"NanoCpus":1000000000,"Memory":1000000000},
            "State":{"StartedAt":"2026-12-08T04:02:45Z", "Health":{"Status":"healthy"}}, "NetworkSettings":{"Ports":{
                "9181/tcp":[{"HostIp":"172.17.0.1","HostPort":"19181"}]}}}
    docker.inspect = lambda name: info
    endpoint = "http://172.17.0.1:19181/v1"
    root = "/opt/models/bge-m3/"
    files = {"model.safetensors": "d"*64, "pytorch_model.bin": "e"*64,
             "tokenizer.json": "a"*64, "config.json": "b"*64, "tokenizer_config.json": "c"*64,
             "1_Pooling/config.json": "d"*64,
             "onnx/model.onnx": "a"*64, "onnx/model.onnx_data": "b"*64,
             "onnx/Constant_7_attr__value": "c"*64}

    state = SimpleNamespace(docker=docker, info=info, endpoint=endpoint, root=root, times={}, files=files,
                            mapped="model.safetensors", inode="123", extra="",
                            cmdline=["text-embeddings-router", *info["Config"]["Cmd"]], environ=[])

    def run(args):
        if args[3] == "sha256sum":
            return "".join(f"{files[name.removeprefix(root)]}  {name}\n" for name in args[4:])
        if args[3] == "cat":
            return f"1000-2000 r--p 00000000 00:01 123 {root}{state.mapped}\n" if state.mapped else ""
        if args[3] == "base64":
            values = state.cmdline if args[4] == "/proc/1/cmdline" else state.environ
            raw = b"".join((value if isinstance(value, bytes) else value.encode()) + b"\0" for value in values)
            return base64.b64encode(raw).decode()
        if args[3] == "readlink":
            return "/usr/local/bin/text-embeddings-router\n"
        if args[3] == "stat":
            def ctime(name):
                value = state.times.get(name, "1700000000.000000000")
                return value if "%.9Z" in args[5] else value.split(".")[0]
            return "".join(f"{state.inode} {ctime(name)}\n" for name in args[6:])
        if args[3] == "find":
            return ("d " + root.rstrip("/") + "\0d " + root + "onnx\0d " + root + "1_Pooling\0"
                    + "".join("f " + root + name + "\0" for name in files) + state.extra)
        raise AssertionError(args)

    docker._run = run
    return state


def test_tei_revision_comes_from_served_weights(tei):
    docker, info, endpoint, root, files = tei.docker, tei.info, tei.endpoint, tei.root, tei.files
    proof = docker.tei_identity("bge", endpoint)
    assert proof["weights"] == "d"*64
    assert proof["container_id"] == info["Id"] and proof["started_at"] == info["State"]["StartedAt"]
    for limit, field in (("Memory", "memory"), ("NanoCpus", "cpus")):
        info["HostConfig"][limit] = 0
        with pytest.raises(ValueError, match="unverified_embedding_endpoint"):
            docker.tei_identity("bge", endpoint)
        assert docker.tei_identity("bge", endpoint, require_limits=False)[field] == 0
        info["HostConfig"][limit] = proof[field]
    for mapped in ("model.safetensors", "onnx/model.onnx_data"):
        tei.mapped = mapped
        for name in ("config.json", "tokenizer.json", "tokenizer_config.json", "1_Pooling/config.json"):
            before = docker.tei_identity("bge", endpoint)
            files[name] = "e"*64 if files[name] != "e"*64 else "f"*64
            after = docker.tei_identity("bge", endpoint)
            assert before["weights"] == after["weights"] and before["model_config"] != after["model_config"]
    tei.mapped = "onnx/model.onnx_data"
    # A preferred root graph may have been removed before the first observation.
    for changed in (root.rstrip("/"), root + "onnx", root + "tokenizer.json"):
        tei.times[changed] = "1800000000.000000000"
        with pytest.raises(ValueError, match="unverified_embedding_weights"):
            docker.tei_identity("bge", endpoint)
        tei.times.clear()
    initial = docker.tei_identity("bge", endpoint)["weights"]
    for name in ("onnx/model.onnx", "onnx/model.onnx_data", "onnx/Constant_7_attr__value"):
        files[name] = "f"*64
        assert docker.tei_identity("bge", endpoint)["weights"] != initial
        initial = docker.tei_identity("bge", endpoint)["weights"]
    tei.inode = "456"
    with pytest.raises(ValueError, match="unverified_embedding_weights"):
        docker.tei_identity("bge", endpoint)
    tei.inode = "123"
    for extra in (f"f {root}model.onnx\0", f"l {root}onnx/another_tensor\0"):
        tei.extra = extra
        with pytest.raises(ValueError, match="unverified_embedding_weights"):
            docker.tei_identity("bge", endpoint)
    tei.extra = ""
    for mapped in ("", "model.safetensors (deleted)", "unknown.bin", "pytorch_model.bin"):
        tei.mapped = mapped
        with pytest.raises(ValueError, match="unverified_embedding_weights"):
            docker.tei_identity("bge", endpoint)
    with pytest.raises(ValueError):
        docker.tei_identity("bge", "http://172.17.0.1:19180/v1")


def test_embedding_may_not_reuse_llm_observations(reference):
    raw = yaml.safe_load(reference.read_text())
    controls = raw["experiment"]["model_controls"]
    controls["memory_embedding"] = dict(controls["memory_llm"])
    reference.write_text(yaml.safe_dump(raw))
    assert "selector/memory_embedding" in preflight_controls(load_deployment(reference))


def test_tei_ctime_retains_nanoseconds(tei):
    tei.info["State"]["StartedAt"] = "2026-12-08T04:02:45.123456789Z"
    for name in (tei.root + "tokenizer.json", tei.root.rstrip("/")):
        tei.times[name] = "1796702565.123456788"
        tei.docker.tei_identity("bge", tei.endpoint)
        for ns in ("123456789", "123456790"):
            tei.times[name] = "1796702565." + ns
            with pytest.raises(ValueError, match="unverified_embedding_weights"):
                tei.docker.tei_identity("bge", tei.endpoint)
        tei.times.clear()


def test_tei_prompt_fingerprint_uses_effective_value_and_hides_text(tei):
    config = json.dumps(tei.info["Config"])

    def identity(args=(), env=()):
        tei.cmdline = tei.cmdline[:5] + list(args)
        tei.environ = list(env)
        result = tei.docker.tei_identity("bge", tei.endpoint)
        assert json.dumps(tei.info["Config"]) == config
        assert "private prompt" not in json.dumps(result)
        return result

    default = identity()
    prompt = identity(["--default-prompt", "private prompt "])
    assert default != prompt
    assert prompt == identity(["--default-prompt=private prompt "], ["DEFAULT_PROMPT=ignored"])
    assert prompt == identity(env=["DEFAULT_PROMPT=private prompt "])
    assert prompt != identity(["--default-prompt", "private prompt"])
    named = identity(["--default-prompt-name=query"])
    assert named != default and named == identity(env=["DEFAULT_PROMPT_NAME=query"])
    assert named != identity(["--default-prompt", "query"])
    assert identity(env=["DEFAULT_PROMPT=private prompt\r\n"]) != identity(
        env=["DEFAULT_PROMPT=private prompt\n"])


def test_tei_prompt_fingerprint_ignores_docker_launch_values(tei):
    tei.info["Config"]["Entrypoint"] = ["/start.sh", "--default-prompt=launcher"]
    tei.info["Config"]["Cmd"] += ["--default-prompt=launch argument"]
    tei.info["Config"]["Env"] = ["DEFAULT_PROMPT=launch environment"]
    default = tei.docker.tei_identity("bge", tei.endpoint)
    assert "default_prompt_sha256" not in default
    tei.environ = ["DEFAULT_PROMPT=router environment"]
    assert tei.docker.tei_identity("bge", tei.endpoint) != default
    tei.environ.append("DEFAULT_PROMPT_NAME=query")
    with pytest.raises(ValueError, match="unverified_embedding_prompt"):
        tei.docker.tei_identity("bge", tei.endpoint)


@pytest.mark.parametrize("args,env", [
    ([], []),
    ([], ["DEFAULT_PROMPT=private prompt\r\n"]),
    ([], ["DEFAULT_PROMPT_NAME=query"]),
    (["--default-prompt=private prompt"], ["DEFAULT_PROMPT=ignored"]),
])
def test_tei_prompt_fingerprint_ignores_unrelated_non_utf8_environment(tei, args, env):
    tei.cmdline += args
    tei.environ = env
    expected = tei.docker.tei_identity("bge", tei.endpoint)
    run = tei.docker._run

    def non_utf8_environment(args):
        result = run(args)
        if args[3:] == ["base64", "/proc/1/environ"]:
            unrelated = b"UNRELATED=\xff\0DEFAULT_PROMPT_EXTRA=\xfe\0\xff=value\0"
            return base64.b64encode(unrelated + base64.b64decode(result)).decode()
        return result

    tei.docker._run = non_utf8_environment
    assert tei.docker.tei_identity("bge", tei.endpoint) == expected


@pytest.mark.parametrize("args,key", [
    (["--default-prompt", "query: "], b"DEFAULT_PROMPT"),
    (["--default-prompt=prefix=xyz"], b"DEFAULT_PROMPT"),
    (["--default-prompt-name", "query"], b"DEFAULT_PROMPT_NAME"),
    (["--default-prompt-name=query"], b"DEFAULT_PROMPT_NAME"),
])
def test_tei_cli_skips_decoding_only_the_overridden_environment_value(tei, args, key):
    tei.cmdline += args
    expected = tei.docker.tei_identity("bge", tei.endpoint)
    tei.environ = [key + b"=\xff"]
    assert tei.docker.tei_identity("bge", tei.endpoint) == expected

    other = b"DEFAULT_PROMPT_NAME" if key == b"DEFAULT_PROMPT" else b"DEFAULT_PROMPT"
    tei.environ = [other + b"=query"]
    with pytest.raises(ValueError, match="unverified_embedding_prompt"):
        tei.docker.tei_identity("bge", tei.endpoint)
    tei.cmdline = tei.cmdline[:-len(args)]
    tei.environ = [key + b"=\xff"]
    with pytest.raises(ValueError, match="unverified_embedding_prompt"):
        tei.docker.tei_identity("bge", tei.endpoint)


@pytest.mark.parametrize("procfile", ["/proc/1/cmdline", "/proc/1/environ"])
@pytest.mark.parametrize("failure", ["unreadable", "truncated", "non_utf8"])
def test_tei_prompt_fingerprint_requires_process_evidence(tei, procfile, failure):
    run = tei.docker._run

    def unavailable(args):
        if args[3:] == ["base64", procfile]:
            if failure == "unreadable":
                raise RuntimeError("could not read process evidence")
            if failure == "non_utf8":
                return base64.b64encode(b"DEFAULT_PROMPT=\xff\0").decode()
            return base64.b64encode(b"incomplete").decode()
        return run(args)

    tei.docker._run = unavailable
    with pytest.raises(ValueError, match="unverified_embedding_prompt"):
        tei.docker.tei_identity("bge", tei.endpoint)
