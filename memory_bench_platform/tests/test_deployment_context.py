import copy
import hashlib
import json
from pathlib import Path

import pytest
import yaml

from memory_bench_platform.deployment_config import load_deployment, resolve_groups
from memory_bench_platform.deployment_context import (
    build_deployment_context,
    collect_hardware_facts,
    finalize_deployment_context,
    hash_dataset,
    native_execution_protocol,
    prepare_run_state,
    probe_run_state,
    record_execution_evidence,
)
from memory_bench_platform.deployment_lifecycle import deploy
from memory_bench_platform.flywheel.schema import sha256_json, write_document
from memory_bench_platform.protocol import CaseRecord, ExecutionSpec, StepRecord
from test_deployment_config import fixture_config
from test_deployment_lifecycle import RecordingDocker


def context_fixture(tmp_path, *, experiment=None):
    path, raw = fixture_config(tmp_path)
    raw["hardware_profile"] = "arm-test"
    raw["experiment"] = experiment or {}
    path.write_text(yaml.safe_dump(raw))
    docker = RecordingDocker()
    state = deploy(path, tmp_path, docker, memory_items=["mem0-common:workers=3"])
    config = load_deployment(path)
    group = resolve_groups(config)[0]
    combo = group.combinations[0]
    context = build_deployment_context(
        state,
        config,
        group,
        combo,
        execution={
            "sample_concurrency": 1,
            "qa_concurrency": None,
            "judge_concurrency": None,
        },
        model_mode="real-model",
        declared_policy=None,
    )
    return context, group, combo, docker, state


def native_protocol(context, **kwargs):
    options = dict(
        cases=[
            CaseRecord(
                case_id="q1", run_id="round-1", title="Q", goal="A", capability="qa"
            )
        ],
        steps=[
            StepRecord(
                step_id="s1",
                case_id="q1",
                name="read",
                operator_kind="memory",
                inputs={"action": "search"},
            )
        ],
        execution=ExecutionSpec(qa_concurrency=3),
        run_contract={
            "selection": {"benchmark_id": "locomo"},
            "evaluation": {"primary_metric": "accuracy"},
            "judging": {},
        },
        entrypoint="native",
        profiling=None,
        trace=None,
    )
    options.update(kwargs)
    return native_execution_protocol(context, **options)


def test_context_scopes_rendered_configs_and_uses_stable_keys(tmp_path):
    context, group, combo, docker, state = context_fixture(tmp_path)
    assert context["protocol_status"] == "planned"
    assert context["hardware"]["profile"] == "arm-test"
    assert set(context["image_ids"]) == {"agent_claw_common", "memory"}
    assert set(context["config_hashes"]) == {
        "agent_claw_common/runtime.json",
        "memory/runtime.yaml",
    }
    memory = next(Path(p) for p in state.config_hashes if "/memory/" in p)
    assert (
        context["config_hashes"]["memory/runtime.yaml"]
        == hashlib.sha256(memory.read_bytes()).hexdigest()
    )
    assert yaml.safe_load(memory.read_text())["server"]["workers"] == 3
    assert str(tmp_path) not in json.dumps(context)
    assert context["preparation_result"]["state_verified"] is False


def test_dataset_hash_is_content_and_relative_path_based(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    for root in (a, b):
        (root / "nested").mkdir()
        (root / "nested" / "x").write_bytes(b"abc")
        (root / "y").write_bytes(b"def")
    assert hash_dataset(a) == hash_dataset(b)
    assert hash_dataset(a / "y") == hashlib.sha256(b"def").hexdigest()
    (b / "nested" / "x").rename(b / "nested" / "z")
    assert hash_dataset(a) != hash_dataset(b)


def test_hardware_unavailable_is_null_without_host_identity(monkeypatch):
    monkeypatch.setattr(
        "memory_bench_platform.deployment_context._hardware_value", lambda *a: None
    )
    facts = collect_hardware_facts()
    assert facts["cpu_model"] is None and facts["memory_gib"] is None
    assert set(facts) == {"cpu_model", "logical_cpus", "memory_gib", "arch", "os"}


def test_freeze_actual_protocol_and_never_rewrite(tmp_path):
    context, *_ = context_fixture(tmp_path)
    path = tmp_path / "run" / "records" / "deployment_context.json"
    write_document(path, context, "deployment-context.schema.json")
    protocol = native_protocol(context)
    frozen = finalize_deployment_context(
        path.parent.parent, execution_protocol=protocol
    )
    assert frozen["protocol_status"] == "frozen"
    assert frozen["execution"]["qa_concurrency"] == 3
    assert protocol["expected_case_set_sha256"]
    assert protocol["quality"]["aggregation"] is None
    assert protocol["controls_status"] == "unverified"
    before = path.read_bytes()
    assert (
        finalize_deployment_context(path.parent.parent, execution_protocol=protocol)
        == frozen
    )
    changed = copy.deepcopy(protocol)
    changed["execution"]["qa_concurrency"] = 4
    with pytest.raises(ValueError, match="context_already_frozen"):
        finalize_deployment_context(path.parent.parent, execution_protocol=changed)
    assert path.read_bytes() == before


def test_round_identity_and_variant_do_not_change_fixed_protocol(tmp_path):
    context, *_ = context_fixture(tmp_path)
    protocol = native_protocol(context)
    changed = copy.deepcopy(context)
    changed["config_hashes"]["memory/runtime.yaml"] = "f" * 64
    changed["preparation_result"]["round"] = 2
    cases = [
        CaseRecord(case_id="q1", run_id="round-2", title="Q", goal="A", capability="qa")
    ]
    assert native_protocol(changed, cases=cases) == protocol
    assert (
        native_protocol(context, execution=ExecutionSpec(qa_concurrency=4)) != protocol
    )
    assert (
        native_protocol(
            context,
            run_contract={
                "selection": {"benchmark_id": "locomo"},
                "judging": {"prompt": "different"},
            },
        )
        != protocol
    )


class StateDocker:
    def __init__(self, digest="a" * 64):
        self.events = []
        self.digest = digest
        self.fail = False

    def exec_json(self, container, command, **kwargs):
        self.events.append(command[0])
        assert kwargs["timeout_seconds"] > 0
        if self.fail:
            return {"ok": False, "secret": "do-not-archive"}
        return {"ok": True, "state_digest": self.digest, "secret": "do-not-archive"}


def configure_state(group, combo):
    from memory_bench_platform.deployment_config import PreparationStep

    for key in ("reset_before_run", "state_probe"):
        setattr(
            group.preparation,
            key,
            PreparationStep(enabled=True, target="memory", command=[key]),
        )


@pytest.mark.parametrize("policy", ["reset_each_run", "read_only_seeded", "carry_over"])
def test_prepare_and_probe_whitelist(tmp_path, policy):
    _, group, combo, *_ = context_fixture(tmp_path)
    configure_state(group, combo)
    docker = StateDocker()
    result = prepare_run_state(
        group,
        combo,
        state_policy=policy,
        docker=docker,
        containers={"memory": "private-id"},
    )
    assert result["state_verified"] is (policy == "reset_each_run")
    if policy != "carry_over":
        post = probe_run_state(
            group, combo, docker=docker, containers={"memory": "private-id"}
        )
        assert post == {"state_digest": "a" * 64}
    assert "secret" not in json.dumps(result)
    if policy == "reset_each_run":
        assert docker.events == ["reset_before_run", "state_probe", "state_probe"]


@pytest.mark.parametrize("missing", ["reset_before_run", "state_probe"])
def test_reset_requires_successful_reset_and_probe(tmp_path, missing):
    _, group, combo, *_ = context_fixture(tmp_path)
    configure_state(group, combo)
    getattr(group.preparation, missing).enabled = False
    with pytest.raises(ValueError, match="state_preparation_failed"):
        prepare_run_state(
            group,
            combo,
            state_policy="reset_each_run",
            docker=StateDocker(),
            containers={"memory": "id"},
        )


def test_false_or_invalid_digest_cannot_verify(tmp_path):
    _, group, combo, *_ = context_fixture(tmp_path)
    configure_state(group, combo)
    for digest, fail in [("bad", False), ("a" * 64, True)]:
        docker = StateDocker(digest)
        docker.fail = fail
        with pytest.raises(ValueError, match="state_preparation_failed"):
            prepare_run_state(
                group,
                combo,
                state_policy="reset_each_run",
                docker=docker,
                containers={"memory": "id"},
            )


def test_post_evidence_preserves_run_and_frozen_context(tmp_path):
    context, *_ = context_fixture(tmp_path)
    write_document(
        tmp_path / "records" / "deployment_context.json",
        context,
        "deployment-context.schema.json",
    )
    (tmp_path / "run.json").write_text(
        json.dumps({"environment": {"existing": 42}, "status": "passed"})
    )
    before = (tmp_path / "records" / "deployment_context.json").read_bytes()
    evidence = {
        "state_verified": True,
        "state_digest": "a" * 64,
        "post_state_digest": "a" * 64,
        "failure_kind": None,
        "reason": None,
    }
    record_execution_evidence(tmp_path, evidence=evidence)
    result = json.loads((tmp_path / "run.json").read_text())
    assert result["environment"] == {"existing": 42, "experiment_evidence": evidence}
    assert (tmp_path / "records" / "deployment_context.json").read_bytes() == before
    with pytest.raises(ValueError):
        record_execution_evidence(tmp_path, evidence={**evidence, "secret": "x"})


def test_read_only_rejects_hidden_writes_before_workflow(tmp_path):
    context, *_ = context_fixture(
        tmp_path, experiment={"state_policy": "read_only_seeded"}
    )
    for kind, inputs in [
        ("memory", {"action": "add"}),
        ("agent", {}),
        ("bash", {}),
        ("memory_plugin", {}),
    ]:
        with pytest.raises(ValueError, match="read_only_workflow_required"):
            native_protocol(
                context,
                steps=[
                    StepRecord(
                        step_id="write",
                        case_id="q1",
                        name="write",
                        operator_kind=kind,
                        inputs=inputs,
                    )
                ],
            )


def test_cli_freezes_context_before_starting_workflow(tmp_path, monkeypatch):
    from memory_bench_platform.cli import main

    context, *_ = context_fixture(tmp_path)
    run_dir = tmp_path / "runs" / "native-freeze"
    write_document(
        run_dir / "records" / "deployment_context.json",
        context,
        "deployment-context.schema.json",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "memory_bench_platform.cli.build_version_selection", lambda *a, **kw: {}
    )

    class BoundaryReached(Exception):
        pass

    def monitor(*args, **kwargs):
        frozen = json.loads(
            (run_dir / "records" / "deployment_context.json").read_text()
        )
        assert frozen["protocol_status"] == "frozen"
        assert frozen["protocol"]["entrypoint"]
        assert frozen["execution"]["qa_concurrency"] == 2
        assert frozen["protocol"]["quality"]["settings_sha256"]
        assert frozen["protocol"]["benchmark_implementation_sha256"]
        assert json.loads((run_dir / "run.json").read_text())["started_at"].endswith(
            ("Z", "+00:00")
        )
        raise BoundaryReached()

    monkeypatch.setattr("memory_bench_platform.cli.ResourceMonitor", monitor)
    fixture = Path(__file__).parent / "fixtures" / "locomo_minimal.json"
    with pytest.raises(BoundaryReached):
        main(
            [
                "run",
                "--benchmark",
                "locomo",
                "--agent",
                "openclaw",
                "--memory-backend",
                "openviking",
                "--data-path",
                str(fixture),
                "--run-id",
                "native-freeze",
                "--qa-concurrency",
                "2",
            ]
        )


@pytest.mark.parametrize("sample_override", [False, True])
def test_deployment_recall_setting_changes_request_archive_and_protocol(tmp_path, monkeypatch, sample_override):
    import runpy
    from subprocess import CompletedProcess

    from memory_bench_platform.cli import main
    from memory_bench_platform.deployment_context import CONTEXT
    from memory_bench_platform.experiment_config import configured_command
    from memory_bench_platform.integration import run_memory_task, sample_runtime_environment
    from memory_bench_platform.protocol import MemoryTaskInput, WorkflowRuntimeContext

    context, *_ = context_fixture(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OPENVIKING_RECALL_LIMIT", raising=False)
    monkeypatch.setenv("OPENVIKING_BIN", "ov")
    monkeypatch.setattr("memory_bench_platform.cli.build_version_selection", lambda *a, **kw: {})
    deployment = tmp_path / "recall-deployment.yaml"
    deployment.write_text("schema: deployment/1\nenv_file: .recall-env\n")
    experiment = tmp_path / "recall-experiment.yaml"
    experiment.write_text("schema: experiment/1\ndeployment:\n  config: recall-deployment.yaml\n")

    class BoundaryReached(Exception):
        pass

    def stop_before_execution(*args, **kwargs):
        raise BoundaryReached()

    monkeypatch.setattr("memory_bench_platform.cli.ResourceMonitor", stop_before_execution)
    platform = Path(__file__).resolve().parents[1]
    recall = runpy.run_path(str(platform / "skills/memories/openviking/scripts/run_operation.py"))["run_operation"]
    fixture = platform / "tests/fixtures/locomo_minimal.json"
    fingerprints = set()

    for limit in (None, "12", "56") if sample_override else (None, "10", "50"):
        global_limit = "10" if sample_override else limit
        (tmp_path / ".recall-env").write_text(
            "HINDSIGHT_RECALL_BUDGET=high\n" + (f"OPENVIKING_RECALL_LIMIT={global_limit}\n" if global_limit else "")
        )
        commands = []
        sample = "fixture-sample-1"
        overrides = {sample: {"HINDSIGHT_RECALL_BUDGET": "low"}}
        if sample_override and limit is not None:
            overrides[sample]["OPENVIKING_RECALL_LIMIT"] = limit
        runtime_path = tmp_path / "sample-runtime.json"
        runtime_path.write_text(json.dumps(overrides))
        sample_args = ["--sample-runtime-config", str(runtime_path)] if sample_override else []

        def ov(command, **kwargs):
            commands.append(command)
            return CompletedProcess(command, 0, "{}", "")

        run_id = f"recall-{limit or 'default'}"
        run_dir = tmp_path / "runs" / run_id
        write_document(run_dir / CONTEXT, context, "deployment-context.schema.json")
        with configured_command(experiment, "experiment") as argv:
            assert argv == ["experiment", "--config", str(deployment)]
            runtime = WorkflowRuntimeContext(
                run_id=run_id,
                run_dir=str(run_dir),
                benchmark_id="locomo",
                agent_id="openclaw",
                memory_id="openviking",
                sample_environments=overrides if sample_override else {},
            )
            request = MemoryTaskInput(
                task_id="recall",
                action="recall",
                inputs={"query": "Where does Nora live?"},
                runtime_context=runtime,
                idempotency_key="recall",
            )

            def run_adapter(command, *, input, env, **kwargs):
                response = recall(json.loads(input), environ=env, command_runner=ov)
                return CompletedProcess(command, 0, json.dumps(response), "")

            with monkeypatch.context() as patch:
                patch.setattr("memory_bench_platform.integration.subprocess.run", run_adapter)
                with sample_runtime_environment(runtime, sample):
                    result = run_memory_task("openviking", request)
            with pytest.raises(BoundaryReached):
                main(["run", "--benchmark", "locomo", "--agent", "openclaw",
                      "--memory-backend", "openviking", "--data-path", str(fixture), "--run-id", run_id, *sample_args])

        assert result.status == "ok"
        request_limit = limit or global_limit
        assert commands[0] == ["ov", "-o", "json", "find", "Where does Nora live?"] + (
            ["--node-limit", request_limit] if request_limit else []
        )
        expected = {"OPENVIKING_RECALL_LIMIT": global_limit}
        contract = json.loads((run_dir / "records/run_contract.json").read_text())
        assert contract["memory_runtime"]["recall_config"] == expected
        config = json.loads((run_dir / "run.json").read_text())["config"]
        assert config["memory_recall_config"] == expected
        sample_config = {sample: {"OPENVIKING_RECALL_LIMIT": limit}} if sample_override and limit else None
        assert contract["memory_runtime"].get("sample_recall_config") == sample_config
        assert config.get("sample_memory_recall_config") == sample_config
        frozen = json.loads((run_dir / CONTEXT).read_text())
        fingerprints.add(frozen["protocol"]["measurement"]["configuration_sha256"])

    assert len(fingerprints) == 3


@pytest.mark.parametrize("private", [False, True])
def test_models_resolve_from_rendered_config_and_withhold_secrets(tmp_path, private):
    path, raw = fixture_config(tmp_path)
    model = {
        "provider": "openai",
        "model": "org/model",
        "revision": "v1",
        "temperature": 0.1,
        "api_key": "never-publish",
    }
    agent = json.loads((tmp_path / "agent.json").read_text())
    agent["llm"] = model
    (tmp_path / "agent.json").write_text(json.dumps(agent))
    raw["experiment"] = {
        "model_controls": {
            "llm": {
                "service": "agent",
                "config": "runtime",
                "provider_class": "/llm/provider",
                "model_id": "/llm/api_key" if private else "/llm/model",
                "revision": "/llm/revision",
                "settings": "/llm",
            }
        }
    }
    path.write_text(yaml.safe_dump(raw))
    docker = RecordingDocker()
    state = deploy(path, tmp_path, docker)
    config = load_deployment(path)
    group = resolve_groups(config)[0]
    context = build_deployment_context(
        state,
        config,
        group,
        group.combinations[0],
        execution={
            "qa_concurrency": 1,
            "judge_concurrency": 1,
            "sample_concurrency": 1,
        },
        model_mode="real-model",
        declared_policy=None,
    )
    actual = context["protocol"]["models"]["llm"]
    assert actual["status"] == ("unverified" if private else "verified")
    if not private:
        assert actual["model_id"] == "org/model"
        assert actual["settings_sha256"] == sha256_json(model)
    assert "never-publish" not in json.dumps(context)


def test_judge_model_and_measurement_conditions_change_protocol(tmp_path, monkeypatch):
    context, *_ = context_fixture(tmp_path)
    contract = {
        "selection": {"benchmark_id": "locomo"},
        "judge_runtime": {
            "api_format": "openai",
            "env": {"model": "TASK2_JUDGE_MODEL", "base_url": "TASK2_JUDGE_URL"},
            "prompt_template_text": "grade this",
            "primary_metric": "accuracy",
        },
    }
    monkeypatch.setenv("TASK2_JUDGE_MODEL", "judge-a")
    monkeypatch.setenv("TASK2_JUDGE_URL", "http://private-address/v1")
    a = native_protocol(context, run_contract=contract)
    assert a["quality"]["judge"]["model_id"] == "judge-a"
    assert a["quality"]["judge"]["status"] == "unverified"  # no immutable revision
    assert a["quality"]["prompt_sha256"] == hashlib.sha256(b"grade this").hexdigest()
    monkeypatch.setenv("TASK2_JUDGE_MODEL", "judge-b")
    assert native_protocol(context, run_contract=contract) != a
    assert "private-address" not in json.dumps(a)
    before = native_protocol(
        context, trace={"mode": "capture", "output_path": "/tmp/round-1"}
    )
    assert (
        native_protocol(
            context, trace={"mode": "capture", "output_path": "/tmp/round-2"}
        )
        == before
    )


def test_analysis_waits_for_parent_evidence_then_reanalysis_uses_it(tmp_path):
    from test_result_analysis import _build_minimal_run
    from memory_bench_platform.result_analysis import analyze_run

    run_dir = tmp_path / "analysis"
    _build_minimal_run(run_dir)
    context, *_ = context_fixture(tmp_path)
    write_document(
        run_dir / "records" / "deployment_context.json",
        context,
        "deployment-context.schema.json",
    )
    before = (run_dir / "records" / "deployment_context.json").read_bytes()
    assert analyze_run(run_dir)["experiment_evidence"]["state_verified"] is None
    evidence = {
        "state_verified": False,
        "state_digest": None,
        "post_state_digest": None,
        "failure_kind": None,
        "reason": None,
    }
    record_execution_evidence(run_dir, evidence=evidence)
    assert analyze_run(run_dir)["experiment_evidence"] == evidence
    assert (run_dir / "records" / "deployment_context.json").read_bytes() == before


def test_evidence_cannot_claim_verified_without_completed_state_checks(tmp_path):
    for fields in (
        {"state_digest": None},
        {"post_state_digest": None},
        {"failure_kind": "system_failure"},
    ):
        evidence = dict(
            state_verified=True,
            state_digest="a" * 64,
            post_state_digest="a" * 64,
            failure_kind=None,
            reason=None,
        )
        evidence.update(fields)
        with pytest.raises(ValueError, match="invalid_execution_evidence"):
            record_execution_evidence(tmp_path, evidence=evidence)


def test_real_docker_reset_and_probe(tmp_path):
    import os
    import subprocess
    from memory_bench_platform.deployment_docker import DockerClient
    from memory_bench_platform.deployment_config import PreparationStep

    image = os.environ.get("MEMORY_BENCH_TEST_DOCKER_IMAGE")
    if not image:
        pytest.skip(
            "set MEMORY_BENCH_TEST_DOCKER_IMAGE to run isolated Docker integration"
        )
    container = subprocess.check_output(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "python3",
            image,
            "-c",
            "import time; time.sleep(120)",
        ],
        text=True,
    ).strip()
    try:
        _, group, combo, *_ = context_fixture(tmp_path)
        digest = hashlib.sha256(b"logical-seed-v1").hexdigest()
        reset = "import pathlib,json,hashlib; pathlib.Path('/tmp/seed').write_bytes(b'logical-seed-v1'); print(json.dumps({'ok':True,'state_digest':hashlib.sha256(b'logical-seed-v1').hexdigest()}))"
        probe = "import pathlib,json,hashlib; print(json.dumps({'ok':True,'state_digest':hashlib.sha256(pathlib.Path('/tmp/seed').read_bytes()).hexdigest()}))"
        for key, code in [("reset_before_run", reset), ("state_probe", probe)]:
            setattr(
                group.preparation,
                key,
                PreparationStep(
                    enabled=True, target="memory", command=["python3", "-c", code]
                ),
            )
        docker = DockerClient()
        containers = {"memory": container}
        prepared = prepare_run_state(
            group,
            combo,
            state_policy="reset_each_run",
            docker=docker,
            containers=containers,
        )
        assert prepared["state_verified"] and prepared["state_digest"] == digest
        assert (
            probe_run_state(group, combo, docker=docker, containers=containers)[
                "state_digest"
            ]
            == digest
        )
        subprocess.run(
            [
                "docker",
                "exec",
                container,
                "python3",
                "-c",
                "import pathlib; pathlib.Path('/tmp/seed').write_bytes(b'mutated')",
            ],
            check=True,
        )
        assert (
            probe_run_state(group, combo, docker=docker, containers=containers)[
                "state_digest"
            ]
            != digest
        )
    finally:
        subprocess.run(
            ["docker", "rm", "-f", container], check=True, stdout=subprocess.DEVNULL
        )


@pytest.mark.parametrize(
    "selector,value,settings",
    [
        ("/llm/authorization", "Bearer DEMO", {}),
        ("/llm/model", "Bearer DEMO", {}),
        ("/llm/model", "valid-model", None),
    ],
)
def test_review_private_or_missing_model_metadata_is_unverified(
    tmp_path, selector, value, settings
):
    from memory_bench_platform.deployment_config import ModelControl
    from memory_bench_platform.deployment_context import _models

    path = tmp_path / "runtime.json"
    path.write_text(
        json.dumps(
            {
                "llm": {
                    "provider": "openai",
                    "model": value,
                    "authorization": value,
                    "revision": "v1",
                    "settings": settings,
                }
            }
        )
    )
    control = ModelControl(
        service="agent",
        config="runtime",
        provider_class="/llm/provider",
        model_id=selector,
        revision="/llm/revision",
        settings="/llm/settings",
    )
    combo = type("Combo", (), {"agent_services": lambda self: ["agent_one"]})()
    result = _models(
        {"llm": control}, combo, {"agent_one/runtime.json": (path, "a" * 64)}
    )
    assert result["llm"]["status"] == "unverified"
    assert "Bearer DEMO" not in json.dumps(result)


def test_review_shared_mock_mode_and_preparation_routing(tmp_path):
    context, group, combo, *_ = context_fixture(tmp_path)
    configure_state(group, combo)
    group.memory_mock_template = group.memory_template
    combo.mock = "agent-mock"
    group.preparation.reset_before_run.target = "mock"
    group.preparation.state_probe.target = "mock"
    calls = []

    class Docker(StateDocker):
        def exec_json(self, container, command, **kw):
            calls.append(container)
            return super().exec_json(container, command, **kw)

    prepare_run_state(
        group,
        combo,
        state_policy="reset_each_run",
        docker=Docker(),
        containers={"mock_memory": "SHARED", "mock_claw_common": "AGENT"},
    )
    assert calls == ["SHARED", "SHARED"]
    # Rebuild with a shared mock, independently of combination-local mock declarations.
    from memory_bench_platform.deployment_context import resolve_model_mode

    combo.mock = None
    assert resolve_model_mode(group, combo, None) == "mock-fixed"
    with pytest.raises(ValueError, match="model_mode_mismatch"):
        resolve_model_mode(group, combo, "real-model")
    with pytest.raises(ValueError, match="model_mode_mismatch"):
        native_protocol(context, trace={"mode": "replay-with-delay"})


def test_review_plugin_hashes_are_stable_and_include_rendered_memory_config(tmp_path):
    from memory_bench_platform.deployment_context import _rendered_configs

    _, group, combo, _, state = context_fixture(tmp_path)
    directory = tmp_path / "plugin"
    directory.mkdir()
    (directory / "memos").mkdir()
    config = {
        "gateway": {"auth": {"token": "random-first"}},
        "plugins": {
            "slots": {"memory": "memory-plugin"},
            "entries": {"memory-plugin": {"config": {"top_k": 3}}},
        },
        "models": {"model": "fixed"},
    }
    file = directory / "openclaw.json"
    file.write_text(json.dumps(config))
    mem = directory / "memos" / "config.yaml"
    mem.write_text("workers: 2")
    state.plugin_runtimes[combo.id] = {
        "group": group.project_key,
        "service": combo.agent_services()[0],
        "directory": str(directory),
    }

    def hashes():
        return {
            key: digest
            for key, (_, digest) in _rendered_configs(
                state, group, {combo.agent_services()[0]: None}
            ).items()
        }

    a = hashes()
    config["gateway"]["auth"]["token"] = "random-second"
    file.write_text(json.dumps(config))
    assert hashes() == a
    config["plugins"]["entries"]["memory-plugin"]["config"]["top_k"] = 4
    file.write_text(json.dumps(config))
    b = hashes()
    assert b["agent_claw_common/openclaw.json"] == a["agent_claw_common/openclaw.json"]
    assert (
        b["memory/agent_claw_common-plugin.json"]
        != a["memory/agent_claw_common-plugin.json"]
    )
    assert b["memory/memos/config.yaml"] == hash_dataset(mem)


def test_review_only_scored_cases_define_expected_question_set(tmp_path):
    context, *_ = context_fixture(tmp_path)
    a = native_protocol(context)
    scored = CaseRecord(case_id="q1", run_id="r", title="Q", goal="A", capability="qa")
    setup = CaseRecord(
        case_id="setup",
        run_id="r",
        title="setup",
        goal="seed",
        capability="setup",
        judge_mode="none",
    )
    assert (
        native_protocol(context, cases=[setup, scored])["expected_case_set_sha256"]
        == a["expected_case_set_sha256"]
    )


def test_declared_storage_topology_and_fixed_agent_image_are_retained(tmp_path):
    path, raw = fixture_config(tmp_path)
    service = {
        "image": {"name": "example/storage:1"},
        "container_port": 9090,
        "healthcheck": ["CMD", "true"],
    }
    raw["vectors"] = {"vector-a": service}
    raw["graphs"] = {"graph-a": service}
    raw["memories"]["mem0"]["service_endpoints"] = {
        "VECTOR_URL": "vector",
        "GRAPH_URL": "graph",
    }
    raw["shared_memory_instances"]["mem0-common"].update(
        vector="vector-a", graph="graph-a"
    )
    path.write_text(yaml.safe_dump(raw))
    docker = RecordingDocker()
    state = deploy(path, tmp_path, docker)
    config = load_deployment(path)
    group = resolve_groups(config)[0]
    context = build_deployment_context(
        state,
        config,
        group,
        group.combinations[0],
        execution={
            "sample_concurrency": 1,
            "qa_concurrency": 1,
            "judge_concurrency": 1,
        },
        model_mode="real-model",
        declared_policy=None,
    )
    assert context["topology"]["vector"] == "vector-a"
    assert context["topology"]["graph"] == "graph-a"
    protocol = native_protocol(context)
    changed = copy.deepcopy(context)
    changed["image_ids"]["agent_claw_common"] = "sha256:" + "f" * 64
    assert native_protocol(changed) != protocol
    changed = copy.deepcopy(context)
    changed["image_ids"]["memory"] = "sha256:" + "f" * 64
    assert native_protocol(changed) == protocol


def test_model_proxy_image_is_archived_and_remains_fixed(tmp_path, monkeypatch):
    from memory_bench_platform.deployment_compose import TOKEN_PROXY_SERVICE

    path, raw = fixture_config(tmp_path)
    raw['memories']['mem0']['model_proxy'] = {
        'image': {'name': 'example/proxy:1'},
        'llm_base_url': 'http://model.invalid/v1',
        'llm_environment': 'LLM_BASE_URL',
    }
    raw['memories']['mem0']['environment_from'] = {'LLM_BASE_URL': 'TEST_LLM_BASE_URL'}
    monkeypatch.setenv('TEST_LLM_BASE_URL', 'http://model.invalid/v1')
    path.write_text(yaml.safe_dump(raw))
    docker = RecordingDocker()
    state = deploy(path, tmp_path, docker)
    config = load_deployment(path)
    group = resolve_groups(config)[0]
    context = build_deployment_context(state, config, group, group.combinations[0],
        execution={'sample_concurrency': 1, 'qa_concurrency': 1, 'judge_concurrency': 1},
        model_mode='real-model', declared_policy=None)
    proxy_id = state.containers[group.project_key][TOKEN_PROXY_SERVICE]
    assert context['image_ids'][TOKEN_PROXY_SERVICE] == state.image_ids[proxy_id]
    assert set(context['image_ids']) == {'agent_claw_common', 'memory', TOKEN_PROXY_SERVICE}
    protocol = native_protocol(context)
    changed = copy.deepcopy(context)
    changed['image_ids'][TOKEN_PROXY_SERVICE] = 'sha256:' + 'f' * 64
    assert native_protocol(changed) != protocol


def test_fixed_protocol_uses_resolved_openclaw_transport(tmp_path, monkeypatch):
    context, *_ = context_fixture(tmp_path)
    contract = {'selection': {'benchmark_id': 'locomo', 'agent_id': 'openclaw'}}
    monkeypatch.delenv('OPENCLAW_GATEWAY_BASE_URL', raising=False)
    monkeypatch.setenv('OPENCLAW_GATEWAY_URL', 'http://private.invalid:1234')
    monkeypatch.setenv('OPENCLAW_TRANSPORT', 'http')
    http = native_protocol(context, run_contract=contract)
    monkeypatch.setenv('OPENCLAW_TRANSPORT', 'cli')
    cli = native_protocol(context, run_contract=contract)
    assert http['measurement']['configuration_sha256'] != cli['measurement']['configuration_sha256']
    monkeypatch.setenv('OPENCLAW_TRANSPORT', ' HTTP ')
    monkeypatch.setenv('OPENCLAW_GATEWAY_URL', 'http://another.invalid:5678')
    assert native_protocol(context, run_contract=contract) == http
    monkeypatch.delenv('OPENCLAW_TRANSPORT')
    assert native_protocol(context, run_contract=contract) == http
    monkeypatch.delenv('OPENCLAW_GATEWAY_URL')
    assert native_protocol(context, run_contract=contract) == cli
    assert 'private.invalid' not in json.dumps(http)


def test_transport_fingerprint_uses_sample_overrides_without_exporting_them(tmp_path, monkeypatch):
    context, *_ = context_fixture(tmp_path)
    contract = {'selection': {'benchmark_id': 'locomo', 'agent_id': 'openclaw'}}
    monkeypatch.setenv('OPENCLAW_TRANSPORT', 'cli')
    cli = native_protocol(context, run_contract=contract)
    http = native_protocol(context, run_contract=contract, client_environments=[
        {'OPENCLAW_TRANSPORT': 'http', 'OPENCLAW_GATEWAY_URL': 'http://private.invalid', 'API_KEY': 'never-export'}])
    assert http != cli
    assert native_protocol(context, run_contract=contract, client_environments=[
        {'OPENCLAW_TRANSPORT': ' HTTP '}]) == http
    assert 'never-export' not in json.dumps(http)
    assert __import__('os').environ['OPENCLAW_TRANSPORT'] == 'cli'


def test_transport_fingerprint_preserves_execution_binding_order(tmp_path, monkeypatch):
    context, *_ = context_fixture(tmp_path)
    contract = {'selection': {'benchmark_id': 'locomo', 'agent_id': 'openclaw'}}
    first = native_protocol(context, run_contract=contract, client_environments=[
        {'OPENCLAW_TRANSPORT': 'http'}, {'OPENCLAW_TRANSPORT': 'cli'}])
    swapped = native_protocol(context, run_contract=contract, client_environments=[
        {'OPENCLAW_TRANSPORT': 'cli'}, {'OPENCLAW_TRANSPORT': 'http'}])
    assert first != swapped


def test_transport_fingerprint_resolves_trace_gateway_before_sample_overrides(tmp_path, monkeypatch):
    context, *_ = context_fixture(tmp_path)
    contract = {'selection': {'benchmark_id': 'locomo', 'agent_id': 'openclaw'},
        'model_dependencies': {'agent_chat': {'base_url_env': 'OPENCLAW_GATEWAY_URL'}}}
    trace = {'mode': 'capture', 'channels': {'agent_chat': {'protocol': 'openai-responses'}}}
    for key in ('OPENCLAW_TRANSPORT', 'OPENCLAW_GATEWAY_URL', 'OPENCLAW_GATEWAY_BASE_URL'):
        monkeypatch.delenv(key, raising=False)
    http = native_protocol(context, run_contract=contract, trace=trace)
    monkeypatch.setenv('OPENCLAW_TRANSPORT', 'cli')
    cli = native_protocol(context, run_contract=contract, trace=trace)
    assert http != cli
    monkeypatch.delenv('OPENCLAW_TRANSPORT')
    assert native_protocol(context, run_contract=contract, trace=trace,
        client_environments=[{'OPENCLAW_TRANSPORT': 'cli'}]) == cli


@pytest.mark.parametrize('changed_field', ['llm_base_url', 'embedding_base_url'])
def test_model_proxy_effective_upstream_configuration_is_fixed(tmp_path, monkeypatch, changed_field):
    from memory_bench_platform.deployment_compose import TOKEN_PROXY_SERVICE

    monkeypatch.setenv('TEST_PROXY_UPSTREAM', 'http://model-a.invalid/v1')
    contexts, effective_configs = [], []
    for index in range(2):
        root = tmp_path / str(index)
        root.mkdir()
        path, raw = fixture_config(root)
        proxy = {'image': {'name': 'example/proxy:1'},
            'llm_base_url': 'http://model-a.invalid/v1',
            'embedding_base_url': 'http://embedding-a.invalid/v1',
            'llm_environment': 'LLM_BASE_URL'}
        if index:
            proxy[changed_field] = 'http://changed-upstream.invalid/v1'
        raw['memories']['mem0']['model_proxy'] = proxy
        raw['memories']['mem0']['environment_from'] = {'LLM_BASE_URL': 'TEST_PROXY_UPSTREAM'}
        path.write_text(yaml.safe_dump(raw))
        docker = RecordingDocker()
        state = deploy(path, root, docker)
        config = load_deployment(path)
        group = resolve_groups(config)[0]
        contexts.append(build_deployment_context(state, config, group, group.combinations[0],
            execution={'sample_concurrency': 1, 'qa_concurrency': 1, 'judge_concurrency': 1},
            model_mode='real-model', declared_policy=None))
        proxy_id = state.containers[group.project_key][TOKEN_PROXY_SERVICE]
        environment = dict(item.split('=', 1) for item in docker.inspect(proxy_id)['Config']['Env'])
        effective_configs.append(json.loads(environment['PROXY_CONFIG']))
    before, after = [native_protocol(context) for context in contexts]
    assert before['measurement']['configuration_sha256'] != after['measurement']['configuration_sha256']
    key = TOKEN_PROXY_SERVICE + '/upstream.json'
    for context, effective in zip(contexts, effective_configs):
        assert context['config_hashes'][key] == sha256_json(effective)
        for field in ('llm_base_url', 'embedding_base_url'):
            assert effective[field] not in json.dumps(context)


def test_qdrant_thread_limits_are_fixed_measurement_conditions(tmp_path):
    path, raw = fixture_config(tmp_path)
    workers = "QDRANT__SERVICE__MAX_WORKERS"
    threads = "QDRANT__STORAGE__PERFORMANCE__MAX_SEARCH_THREADS"
    raw["vectors"] = {"database": {"image": {"name": "qdrant/qdrant:v1.15.3"},
                                   "container_port": 6333, "healthcheck": ["CMD", "true"],
                                   "fingerprint_env": [workers, threads],
                                   "environment": {workers: "4", threads: "4"}}}
    raw["memories"]["mem0"]["service_endpoints"] = {"VECTOR_URL": "vector"}
    raw["shared_memory_instances"]["mem0-common"]["vector"] = "database"
    path.write_text(yaml.safe_dump(raw))
    state = deploy(path, tmp_path, RecordingDocker())
    config = load_deployment(path)
    group, = resolve_groups(config)

    def fingerprint(w, t, other):
        group.vector_template.environment.update({workers: w, threads: t, "OTHER": other})
        context = build_deployment_context(
            state, config, group, group.combinations[0], execution={"sample_concurrency": 1,
            "qa_concurrency": 1, "judge_concurrency": 1}, model_mode="real-model", declared_policy=None)
        assert context["config_hashes"]["vector/service-env"] == sha256_json({workers: w, threads: t})
        return native_protocol(context)["measurement"]["configuration_sha256"]

    original = fingerprint("4", "4", "a")
    assert original == fingerprint("4", "4", "b")
    assert len({original, fingerprint("8", "4", "a"), fingerprint("4", "8", "a")}) == 3
