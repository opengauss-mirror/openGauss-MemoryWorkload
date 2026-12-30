"""Archive resolved experiment inputs without exporting deployment secrets."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import platform
import re
import runpy
import subprocess
import tempfile
import time
from pathlib import Path

import yaml

from .deployment_config import _pointer_value
from .deployment_compose import TOKEN_PROXY_SERVICE, model_proxy_service
from .flywheel.schema import (
    canonical_json,
    sha256_json,
    validate_document,
    validate_definition,
    write_document,
)
from .loader import public_model_identifier
from .paths import SKILLS_ROOT

SCHEMA = "deployment-context.schema.json"
CONTEXT = "records/deployment_context.json"
_SHA = re.compile(r"^[a-f0-9]{64}$")


def _hardware_value(name):
    try:
        if platform.system() == "Darwin":
            key = {"cpu_model": "machdep.cpu.brand_string", "memory_gib": "hw.memsize"}[
                name
            ]
            value = subprocess.check_output(["sysctl", "-n", key], text=True).strip()
            return int(value) // 1024**3 if name == "memory_gib" else value
        if name == "memory_gib":
            line = next(
                line
                for line in Path("/proc/meminfo").read_text().splitlines()
                if line.startswith("MemTotal:")
            )
            return int(line.split()[1]) // 1024**2
        rows = dict(
            line.split(":", 1)
            for line in Path("/proc/cpuinfo").read_text().splitlines()
            if ":" in line
        )
        return next(
            (
                v.strip()
                for k, v in rows.items()
                if k.strip() in ("model name", "Hardware", "CPU part")
            ),
            None,
        )
    except (OSError, ValueError, StopIteration, subprocess.SubprocessError):
        return None


def collect_hardware_facts() -> dict:
    return dict(
        cpu_model=_hardware_value("cpu_model"),
        logical_cpus=os.cpu_count(),
        memory_gib=_hardware_value("memory_gib"),
        arch=platform.machine() or None,
        os=platform.system() or None,
    )


def hash_dataset(path: Path) -> str:
    if path.is_file():
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()
    if not path.is_dir():
        raise ValueError("dataset_unavailable")
    return sha256_json(
        [
            [p.relative_to(path).as_posix(), hash_dataset(p)]
            for p in sorted(path.rglob("*"))
            if p.is_file()
        ]
    )


def _agent_key(combo):
    # A host process has a logical Agent ID but no container name.
    services = combo.agent_services()
    return services[0] if services else combo.agent


def _services(group, combo):
    result = {name: group.agents[combo.id] for name in combo.agent_services()}
    for name, template in [
        ("memory", group.memory_template),
        ("vector", group.vector_template),
        ("graph", group.graph_template),
        (
            "mock_memory" if group.shared_memory_instance_id else "mock",
            group.memory_mock_template,
        ),
    ]:
        if template and template.placement != "agent":
            result[name] = template
    if combo.id in group.agent_mocks:
        result["mock_" + combo.id.replace("-", "_")] = group.agent_mocks[combo.id]
    if combo.gateway_pool:
        result["gateway_pool_" + combo.id.replace("-", "_")] = group.gateway_pools[
            combo.id
        ]
    if proxy := model_proxy_service(group):
        result[TOKEN_PROXY_SERVICE] = proxy
    return result


def _rendered_configs(state, group, services):
    # State records exact rendered paths; only archive their logical service/file keys.
    result = {}
    for source, digest in state.config_hashes.items():
        path = Path(source)
        if path.parent.name not in services or path.parent.parent.name != "configs":
            continue
        if path.parent.parent.parent.name != group.project_key:
            continue
        if hash_dataset(path) != digest:
            raise ValueError("rendered_config_changed")
        result[f"{path.parent.name}/{path.name}"] = (path, digest)
    for binding in state.plugin_runtimes.values():
        if binding["group"] == group.project_key and binding["service"] in services:
            path = Path(binding["directory"]) / "openclaw.json"
            if path.is_file():
                config = json.loads(path.read_text())
                fixed = copy.deepcopy(config)
                fixed.get("gateway", {}).get("auth", {}).pop("token", None)
                plugins = fixed.get("plugins", {})
                selected = set(plugins.get("slots", {}).values()) - {"none"}
                memory_settings = {}
                for key in selected:
                    entry = plugins.get("entries", {}).get(key)
                    if entry and "config" in entry:
                        memory_settings[key] = entry.pop("config")
                result[binding["service"] + "/openclaw.json"] = (
                    path,
                    sha256_json(fixed),
                )
                if memory_settings:
                    result["memory/" + binding["service"] + "-plugin.json"] = (
                        path,
                        sha256_json(memory_settings),
                    )
                for extra in sorted(Path(binding["directory"]).glob("*/config.yaml")):
                    if extra.parent.name not in (
                        "state",
                        "official",
                        "workspace",
                        "qa-workspace",
                    ):
                        result[
                            "memory/"
                            + extra.relative_to(binding["directory"]).as_posix()
                        ] = (extra, hash_dataset(extra))
    return result


def _models(controls, combo, rendered):
    result = {}
    for role, control in controls.items():
        model = dict(
            provider_class=None,
            model_id=None,
            revision=None,
            settings_sha256=None,
            status="unverified",
        )
        service = _agent_key(combo) if control.service == "agent" else "memory"
        candidates = [
            path
            for key, (path, _) in rendered.items()
            if key.split("/")[0] == service
            and key.split("/", 1)[1].rsplit(".", 1)[0] == control.config
        ]
        if candidates:
            path = candidates[0]
            data = (
                json.loads(path.read_text())
                if path.suffix == ".json"
                else yaml.safe_load(path.read_text())
            )
            try:
                values = {
                    key: _pointer_value(data, getattr(control, key))
                    for key in ("provider_class", "model_id", "revision")
                }
                settings = _pointer_value(data, control.settings)
                # Invalid/private identifiers are withheld, never echoed by validation errors.
                probe = dict(
                    **values, settings_sha256=sha256_json(settings), status="verified"
                )
                if (
                    not isinstance(settings, dict)
                    or not settings
                    or not all(public_model_identifier(value) for value in values.values())
                ):
                    raise ValueError("unknown_model")
                leaves = {
                    "provider_class": {
                        "provider",
                        "provider_class",
                        "api_format",
                        "api_type",
                    },
                    "model_id": {"model", "model_id", "model_name"},
                    "revision": {
                        "revision",
                        "version",
                        "model_revision",
                        "model_version",
                    },
                }
                if any(
                    getattr(control, key).rsplit("/", 1)[-1] not in leaves[key]
                    for key in leaves
                ):
                    raise ValueError("unknown_model_selector")
                if any(
                    re.search(
                        r"(?i)(password|secret|token|api.?key|endpoint|base.?url)",
                        getattr(control, key),
                    )
                    for key in ("provider_class", "model_id", "revision")
                ):
                    raise ValueError("private_model_selector")
                validate_definition(probe, SCHEMA, "model")
                model = probe
            except (ValueError, TypeError, KeyError):
                pass
        result[role] = model
    return result


def adapter_env_digest(names, env):
    return sha256_json({name: env.get(name) for name in sorted(names)})


def _adapter_hashes(group, combo, env, models):
    from .loader import agent_qa_settings, load_agent_skill, load_memory_skill, load_all_skills

    agent = load_agent_skill(SKILLS_ROOT, group.agents[combo.id].skill)
    memory = load_memory_skill(SKILLS_ROOT, group.memory_template.skill)
    if combo.memory_integration == "agent_plugin":
        memory = next((item for item in load_all_skills(SKILLS_ROOT)["memory_plugins"]
                       if item.agent == agent.id and item.memory == memory.id), None)
    hashes = {}
    qa = agent_qa_settings(SKILLS_ROOT, agent, env)
    if qa:
        env = {**env, agent.runtime["qa"]["model_env"]: qa["model_id"]}
        if "patch_sha256" in qa:
            hashes[_agent_key(combo) + "/qa-patch"] = qa["patch_sha256"]
        models["agent_llm"] = dict(model_id=qa["model_id"], provider_class=None,
                                   revision=None, settings_sha256=qa.get("patch_sha256"), status="unverified")
    for name, skill in [(_agent_key(combo), agent), ("memory", memory)]:
        if skill and skill.behavior_env:
            hashes[name + "/adapter-env"] = adapter_env_digest(skill.behavior_env, env)
    return hashes


def build_deployment_context(
    state, config, group, combination, *, execution, model_mode, declared_policy, docker=None, child_env=None,
    tei_runtime=None,
):
    resolve_model_mode(group, combination, model_mode)
    if declared_policy is not None:
        validate_definition(declared_policy, "compare-result.schema.json", "policy")
    services = _services(group, combination)
    rendered = _rendered_configs(state, group, services)
    config_hashes = {key: digest for key, (_, digest) in rendered.items()}
    for name, service in services.items():
        if service.fingerprint_env:
            config_hashes[name + "/service-env"] = sha256_json(
                {key: service.environment[key] for key in service.fingerprint_env}
            )
    if proxy := services.get(TOKEN_PROXY_SERVICE):
        config_hashes[TOKEN_PROXY_SERVICE + "/upstream.json"] = sha256_json(
            json.loads(proxy.environment["PROXY_CONFIG"])
        )
    prep = _preparation(group, combination)
    experiment = config.experiment
    shared = config.shared_memory_instances.get(combination.memory_instance)
    protocol = {
        "entrypoint": None,
        "expected_case_set_sha256": None,
        "benchmark_implementation_sha256": None,
        "execution": execution.copy(),
        "quality": {
            "capability": "unknown",
            "primary_metric": None,
            "aggregation": None,
            "correctness_checks": [],
            "judge": None,
            "prompt_sha256": None,
            "settings_sha256": None,
        },
        "models": _models(experiment.model_controls, combination, rendered),
        "resource_limits": {
            name: (
                template.resources.model_dump()
                if template.resources
                else dict(cpus=None, memory_mb=None, numa_node=None)
            )
            for name, template in services.items()
        },
        "measurement": {
            "source_policy": "auto",
            "configuration_sha256": None,
            "timing_contract_version": None,
            "extractor_version": None,
            "warmup_sha256": sha256_json(
                combination.preparation.warmup.model_dump(mode="json")
            ),
            "retry_sha256": None,
            "timeout_sha256": None,
        },
        "state": {
            "policy": experiment.state_policy,
            "preparation_sha256": sha256_json(
                {
                    key: getattr(prep, key).model_dump(mode="json")
                    for key in ("reset_before_run", "state_probe")
                }
            ),
            "expected_digest": None,
        },
        "optimization_target": experiment.optimization_target,
        "controls_status": "unverified",
    }
    if child_env is not None or group.agents[combination.id].placement == "host":
        env = child_env if child_env is not None else os.environ
        config_hashes.update(_adapter_hashes(group, combination, env, protocol["models"]))
    if group.memory_template.environment.get("OGMEM_STATE_MODE") == "fresh-instance-v1":
        mounts = {m.target: m.resolve_source(group.source_root) for m in group.memory_template.config_mounts}
        scripts = {}
        for key in ("reset_before_run", "state_probe"):
            action = getattr(prep, key)
            if (action.target != "memory" or not action.enabled or len(action.command) != 2
                    or action.command[0] != "python3" or action.command[1] not in mounts):
                raise ValueError("unverified_state_script")
            path = mounts[action.command[1]]
            digest = hash_dataset(path)
            if state.source_hashes.get(str(path)) != digest:
                raise ValueError("state_script_changed")
            scripts[key] = digest
        protocol["state"]["preparation_sha256"] = sha256_json([protocol["state"]["preparation_sha256"], scripts])
    if docker is not None and experiment.model_controls:
        from .model_identity import identity_from_verify, valid_selectors

        observed = {}
        for role, control in experiment.model_controls.items():
            if not valid_selectors(control, role):
                raise ValueError("model_selector_mismatch")
            names = combination.agent_services() if control.service == "agent" else ["memory"]
            identities = []
            for name in names:
                if name not in observed:
                    cid = state.containers[group.project_key][name]
                    check = services[name].verify
                    result = docker.exec_json(cid, check.command)
                    if not check.accepts_version(result.get("version"), skill=services[name].skill):
                        raise ValueError("verify_version_changed")
                    observed[name] = result.get("effective_parameters", {})
                if role == "memory_embedding" and "BENCH_TEI_CONTAINER" in services[name].environment:
                    emb = observed[name].get("embedding", {})
                    proof = docker.tei_identity(services[name].environment["BENCH_TEI_CONTAINER"],
                                                emb["settings"]["endpoint"])
                    if tei_runtime is not None:
                        tei_runtime["before"] = proof.copy()
                    emb["revision"] = proof["weights"]
                    emb["settings"]["runtime"] = {k: v for k, v in proof.items()
                                                  if k not in ("container_id", "started_at")}
                identities.append(identity_from_verify(observed[name], control))
            if any(identity != identities[0] for identity in identities):
                raise ValueError("replica_model_mismatch")
            protocol["models"][role] = identities[0]
        for name, kind, service in [(_agent_key(combination), "agents", group.agents[combination.id]),
                                    ("memory", "memories", group.memory_template)]:
            root = SKILLS_ROOT / kind / service.skill
            config_hashes[name + "/adapter"] = sha256_json({
                f.relative_to(root).as_posix(): hash_dataset(f)
                for f in root.rglob("*.py") if "__pycache__" not in f.parts
            })
    context = dict(
        schema="deployment-context/1",
        deployment=config.name,
        combination=combination.id,
        memory_instance=group.memory_instance_id,
        deployment_config_sha256=state.config_sha256,
        config_hashes=config_hashes,
        image_ids={
            name: state.image_ids[cid]
            for name, cid in state.containers[group.project_key].items()
            if name in services
        },
        topology=dict(
            agent=combination.agent,
            memory=shared.memory if shared else combination.memory,
            agent_replicas=len(combination.agent_services()) or None,
            gateway_pool=combination.gateway_pool,
            vector=shared.vector if shared else combination.vector,
            graph=shared.graph if shared else combination.graph,
            mock=combination.mock or (shared.mock if shared else None),
        ),
        execution=execution.copy(),
        dataset_sha256=hash_dataset(group.source_root / combination.data_path),
        model_mode=model_mode,
        protocol_status="planned",
        protocol=protocol,
        preparation_result=dict(state_verified=False, state_digest=None, round=1),
        hardware=dict(profile=config.hardware_profile, facts=collect_hardware_facts()),
        declared_policy_sha256=(
            sha256_json(declared_policy) if declared_policy is not None else None
        ),
    )
    validate_document(context, SCHEMA)
    return context


def resolve_model_mode(group, combination, declared=None):
    actual = (
        "mock-fixed" if combination.mock or group.memory_mock_template else "real-model"
    )
    if declared is not None and declared != actual:
        raise ValueError("model_mode_mismatch")
    return actual


def write_declared_policy(run_dir, policy):
    validate_definition(policy, "compare-result.schema.json", "policy")
    _atomic_json(run_dir / "records" / "declared_policy.json", policy)


def _preparation(group, combo):
    # A combination may supply per-run commands; otherwise inherit its shared seed preparation.
    if (
        combo.preparation.reset_before_run.enabled
        or combo.preparation.state_probe.enabled
    ):
        return combo.preparation
    return group.preparation


def _state_command(group, combo, step, docker, containers):
    from .deployment_lifecycle import _target_services

    if not step.enabled:
        raise ValueError("state_preparation_failed")
    digests = {}
    shared = (
        group.shared_memory_instance_id
        and _preparation(group, combo) is group.preparation
    )
    deadline = time.monotonic() + step.timeout_seconds
    try:
        for service in _target_services(group, step.target, None if shared else combo):
            for _ in range(step.consecutive_successes):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("state_preparation_failed")
                result = docker.exec_json(
                    containers[service], step.command, timeout_seconds=remaining
                )
                if (
                    result.get("ok") is not True
                    or not isinstance(result.get("state_digest"), str)
                    or not _SHA.fullmatch(result["state_digest"])
                    or service in digests
                    and digests[service] != result["state_digest"]
                ):
                    raise ValueError("state_preparation_failed")
                digests[service] = result["state_digest"]
    except Exception:
        raise ValueError("state_preparation_failed") from None
    return next(iter(digests.values())) if len(digests) == 1 else sha256_json(digests)


def probe_run_state(group, combination, *, docker, containers) -> dict:
    digest = _state_command(
        group,
        combination,
        _preparation(group, combination).state_probe,
        docker,
        containers,
    )
    return {"state_digest": digest}


def prepare_run_state(group, combination, *, state_policy, docker, containers) -> dict:
    result = dict(state_verified=False, state_digest=None, round=1)
    if state_policy == "carry_over":
        return result
    if state_policy not in ("reset_each_run", "read_only_seeded"):
        raise ValueError("state_preparation_failed")
    if state_policy == "reset_each_run":
        reset = _state_command(
            group,
            combination,
            _preparation(group, combination).reset_before_run,
            docker,
            containers,
        )
    digest = probe_run_state(group, combination, docker=docker, containers=containers)[
        "state_digest"
    ]
    if state_policy == "reset_each_run" and reset != digest:
        raise ValueError("state_preparation_failed")
    return dict(
        state_verified=state_policy == "reset_each_run", state_digest=digest, round=1
    )


def _atomic_json(path, payload, *, schema=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix="." + path.name)
    os.close(fd)
    temporary = Path(temporary)
    try:
        if schema:
            write_document(temporary, payload, schema)
        else:
            temporary.write_text(canonical_json(payload) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def finalize_deployment_context(run_dir: Path, *, execution_protocol: dict) -> dict:
    path = run_dir / CONTEXT
    context = json.loads(path.read_text())
    validate_document(context, SCHEMA)
    if context["protocol_status"] == "frozen":
        if context["protocol"] != execution_protocol:
            raise ValueError("context_already_frozen")
        return context
    context.update(
        protocol_status="frozen",
        protocol=copy.deepcopy(execution_protocol),
        execution=execution_protocol["execution"].copy(),
    )
    validate_document(context, SCHEMA)
    _atomic_json(path, context, schema=SCHEMA)
    return context


def _measurement_controls(profiling, trace):
    profiling, trace = copy.deepcopy(profiling), copy.deepcopy(trace)
    if trace:
        trace.pop("output_path", None)
        bundle = trace.pop("bundle_path", None)
        trace["bundle_sha256"] = hash_dataset(Path(bundle)) if bundle else None
        for channel in trace.get("channels", {}).values():
            channel.pop("listen_url", None)
    if profiling:
        for target in profiling.get("external_targets", {}).values():
            target.pop("host_pid", None)
            target.pop("cgroup_path", None)
        internal = profiling.get("internal_trace", {})
        internal.pop("path", None)
        mapping = internal.pop("stage_map", None)
        internal["stage_map_sha256"] = hash_dataset(Path(mapping)) if mapping else None
    return {"profiling": profiling, "trace": trace}


def _agent_transports(run_contract, environments, trace=None):
    if run_contract["selection"].get("agent_id") != "openclaw":
        return None
    resolve_transport = runpy.run_path(
        str(SKILLS_ROOT / "agents" / "openclaw" / "scripts" / "run_task.py")
    )["resolve_transport"]
    environment = dict(os.environ)
    # Trace activation supplies these endpoints before sample bindings are applied.
    for channel in (trace or {}).get("channels", {}):
        dependency = run_contract.get("model_dependencies", {}).get(channel, {})
        name = dependency.get("base_url_env")
        if name in {"OPENCLAW_GATEWAY_URL", "OPENCLAW_GATEWAY_BASE_URL"}:
            environment[name] = "trace-binding"
    return [resolve_transport({**environment, **env}) for env in environments or [{}]]


# New sources must be classified. Mixed execution/reporting modules stay in the key.
_EXECUTION = frozenset("""
__init__.py adapters/__init__.py adapters/locomo/__init__.py adapters/locomo/artifacts.py
adapters/locomo/diagnostics.py adapters/locomo/metrics_bridge.py adapters/locomo/report_bridge.py adapters/locomo/runtime.py
adapters/locomo/timing.py answer_prompts.py backends.py benchmark_scenario.py
cli.py compatibility.py composer.py deployment_compose.py
deployment_config.py deployment_config_files.py deployment_context.py deployment_docker.py
deployment_env.py deployment_golden.py deployment_lifecycle.py deployment_plugin_package.py
deployment_plugins.py deployment_run.py deployment_store.py deployment_volume_digest.py
evaluation.py evaluation_profiles.py evaluation_targets.py executor.py
experiment_config.py flywheel/__init__.py flywheel/schema.py flywheel/snapshot.py
flywheel/stats.py integration.py judge_handlers.py judges.py
loader.py locomo_test_artifacts.py locomo_test_metrics_bridge.py locomo_test_runtime_bridge.py
locomo_test_timing.py manifests.py memory_probe.py model_identity.py
multi_user_cli.py multi_user_config.py multi_user_replay.py multi_user_runtime.py
official_small_timing.py paths.py planner.py profiling_archive.py
profiling_config.py profiling_experiment.py profiling_perf.py profiling_phase.py
profiling_run.py profiling_targets.py profiling_trace_import.py protocol.py
resource_monitor.py storage.py token_collectors.py token_proxy.py
token_proxy_audit.py token_usage.py trace_runtime/__init__.py trace_runtime/bundle.py
trace_runtime/matching.py trace_runtime/openclaw_importer.py trace_runtime/platform.py trace_runtime/protocol.py
trace_runtime/redaction.py trace_runtime/identity.py trace_runtime/json_codec.py trace_runtime/runtime.py versioning.py workflow.py
workflow_inputs.py workflow_operators.py
""".split())
_OFFLINE = frozenset("""
external_report_import.py flywheel/archive.py flywheel/baseline.py flywheel/compare.py
flywheel/findings.py flywheel/report.py locomo_test_diagnostics.py locomo_test_report_bridge.py
multi_user_report.py official_small_diagnostics.py profiling_analysis.py profiling_report.py
profiling_trace_analysis.py reporter.py result_analysis.py
""".split())


def implementation_digest(package):
    paths = {f.relative_to(package).as_posix(): f for f in package.rglob("*.py")
             if "__pycache__" not in f.parts}
    if paths.keys() - _EXECUTION - _OFFLINE:
        raise ValueError("unclassified_execution_dependency")
    return sha256_json({k: hash_dataset(paths[k]) for k in paths.keys() & _EXECUTION})


def write_build_identity(run_dir):
    package = Path(__file__).parent
    _atomic_json(run_dir / "records/build_identity.json", {
        f.relative_to(package).as_posix(): hash_dataset(f)
        for f in package.rglob("*.py") if "__pycache__" not in f.parts
    })


def native_execution_protocol(
    context, *, cases, steps, execution, run_contract, entrypoint, profiling, trace,
    client_environments=None, declared_policy=None,
):
    if trace and trace.get("mode") in (
        "mock-fixed",
        "replay-zero-delay",
        "replay-with-delay",
    ):
        if trace["mode"] != context["model_mode"]:
            raise ValueError("model_mode_mismatch")
    protocol = copy.deepcopy(context["protocol"])
    protocol["entrypoint"] = entrypoint
    protocol["execution"] = {
        key: getattr(execution, key) for key in context["execution"]
    }
    # run_id and timestamps identify a round, not the fixed question set.
    protocol["expected_case_set_sha256"] = sha256_json(
        sorted(
            [
                case.model_dump(mode="json", exclude={"run_id"})
                for case in cases
                if case.judge_mode != "none"
            ],
            key=lambda c: c["case_id"],
        )
    )
    benchmark = run_contract["selection"]["benchmark_id"]
    root = SKILLS_ROOT / "benchmarks" / benchmark
    implementations = {
        "benchmark/" + p.relative_to(root).as_posix(): hash_dataset(p)
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    }
    package = Path(__file__).parent
    implementations["platform/execution-v2"] = implementation_digest(package)
    protocol["benchmark_implementation_sha256"] = sha256_json(implementations)
    quality = protocol["quality"]
    judge_runtime = {
        key: value
        for key, value in run_contract.get("judge_runtime", {}).items()
        if key != "handler_path"
    }
    quality["settings_sha256"] = sha256_json(
        {key: run_contract.get(key) for key in ("evaluation", "judging")}
        | {"judge_runtime": judge_runtime}
    )
    prompt = judge_runtime.get("prompt_template_text")
    quality["prompt_sha256"] = (
        hashlib.sha256(prompt.encode()).hexdigest() if isinstance(prompt, str) else None
    )
    # Freeze the trusted declarative aggregation selected before measurement.
    from .flywheel.snapshot import quality_declaration

    declaration = quality_declaration(benchmark, run_contract.get("evaluation", {}))
    if declaration:
        quality.update(declaration)
    quality["primary_metric"] = run_contract.get("evaluation", {}).get(
        "primary_metric"
    ) or judge_runtime.get("primary_metric")
    from .model_identity import judge_identity, controls_status
    from .flywheel.snapshot import EXTRACTOR_VERSION, TIMING_CONTRACT_VERSION

    if judge_runtime:
        quality["judge"] = judge_identity(judge_runtime)
    allow = bool(declared_policy and declared_policy.get("allow_unrevisioned_models") is True
                 and context["declared_policy_sha256"] == sha256_json(declared_policy))
    judge = quality["judge"]
    models = protocol["models"]
    if allow:
        for item in [*models.values(), judge]:
            if item and item.get("revision_status") == "model_revision_unverifiable":
                item["status"] = "verified"
    if judge or quality["capability"] == "performance_only":
        protocol["controls_status"] = controls_status(models, judge, allow_unrevisioned=allow)
    measurement = protocol["measurement"]
    measurement.update(timing_contract_version=TIMING_CONTRACT_VERSION,
                       extractor_version=EXTRACTOR_VERSION)
    measurement["source_policy"] = (
        "profiling" if profiling is not None else "step_timing"
    )
    targets = protocol["optimization_target"]
    fixed_configs = {
        key: digest
        for key, digest in context["config_hashes"].items()
        if key.split("/")[0] == TOKEN_PROXY_SERVICE or not any(
            key.split("/")[0] == target or key.split("/")[0].startswith(target + "_")
            for target in targets
        )
    }
    fixed_images = {
        key: digest
        for key, digest in context["image_ids"].items()
        if key == TOKEN_PROXY_SERVICE
        or not any(key == target or key.startswith(target + "_") for target in targets)
    }
    memory_runtime = run_contract.get("memory_runtime", {})
    recall_config = memory_runtime.get("recall_config")
    sample_recall_config = memory_runtime.get("sample_recall_config")
    measurement["configuration_sha256"] = sha256_json(
        _measurement_controls(profiling, trace)
        | {
            "fixed_configs": fixed_configs,
            "fixed_images": fixed_images,
            "execution": {k: getattr(execution, k) for k in (
                "case_mode", "max_parallel_steps", "sample_concurrency", "qa_concurrency",
                "qa_per_sample", "judge_concurrency", "fail_fast", "default_retry_limit",
                "default_timeout_seconds",
            )},
            "agent_transports": _agent_transports(run_contract, client_environments, trace),
            **({"memory_recall_config": recall_config} if recall_config else {}),
            **({"sample_memory_recall_config": sample_recall_config} if sample_recall_config else {}),
        }
    )
    measurement["retry_sha256"] = sha256_json(
        {
            "default": execution.default_retry_limit,
            "steps": {s.step_id: s.retry_limit for s in steps},
        }
    )
    measurement["timeout_sha256"] = sha256_json(
        {
            "default": execution.default_timeout_seconds,
            "steps": {s.step_id: s.timeout_seconds for s in steps},
        }
    )
    if protocol["state"]["policy"] == "read_only_seeded":
        # Generic agents/bash/plugins can write invisibly; only explicit read-only memory operations qualify.
        if any(
            s.operator_kind not in ("memory", "wait")
            or s.operator_kind == "memory"
            and s.inputs.get("action") not in ("search", "recall", "get", "list")
            for s in steps
        ):
            raise ValueError("read_only_workflow_required")
    return protocol


def record_execution_evidence(run_dir: Path, *, evidence: dict) -> None:
    expected = {
        "state_verified",
        "state_digest",
        "post_state_digest",
        "failure_kind",
        "reason",
    }
    if set(evidence) != expected or type(evidence["state_verified"]) is not bool:
        raise ValueError("invalid_execution_evidence")
    if any(
        value is not None and (not isinstance(value, str) or not _SHA.fullmatch(value))
        for value in (evidence["state_digest"], evidence["post_state_digest"])
    ):
        raise ValueError("invalid_execution_evidence")
    if evidence["failure_kind"] not in (
        None,
        "system_failure",
        "harness_failure",
        "unknown_failure",
    ):
        raise ValueError("invalid_execution_evidence")
    if evidence["state_verified"] and (
        evidence["state_digest"] is None
        or evidence["post_state_digest"] is None
        or evidence["failure_kind"] is not None
    ):
        raise ValueError("invalid_execution_evidence")
    if evidence["reason"] is not None and not re.fullmatch(
        "[a-z][a-z0-9_]{0,127}", evidence["reason"]
    ):
        raise ValueError("invalid_execution_evidence")
    path = run_dir / "run.json"
    if path.exists():
        record = json.loads(path.read_text())
        record.setdefault("environment", {})["experiment_evidence"] = evidence.copy()
        _atomic_json(path, record)


def preflight_controls(config):
    """Only deployments opting into runtime model controls require this gate."""
    from .deployment_config import resolve_groups
    from .model_identity import ROLES, valid_selectors

    exp = config.experiment
    gaps = set()
    if not config.hardware_profile:
        gaps.add("hardware_profile")
    if not exp.comparison_policy:
        gaps.add("comparison_policy")
    if exp.state_policy == "carry_over":
        gaps.add("state_policy")
    for group in resolve_groups(config):
        for combo in group.combinations:
            if not (group.source_root / combo.data_path).exists():
                gaps.add("dataset")
            prep = _preparation(group, combo)
            for key in ("state_probe", "reset_before_run"):
                if key == "reset_before_run" and exp.state_policy != "reset_each_run":
                    continue
                step = getattr(prep, key)
                if not step.enabled or not step.command:
                    gaps.add(key)
            services = _services(group, combo)
            for name, service in services.items():
                limits = service.resources
                if not limits or not limits.cpus or not limits.memory_mb:
                    gaps.add("resources/" + name)
            for role in ROLES:
                control = exp.model_controls.get(role)
                agent = role == "agent_llm"
                svc = services.get(_agent_key(combo) if agent else "memory")
                if (not control or control.service != ("agent" if agent else "memory")
                        or not svc or not svc.verify or not svc.verify.command
                        or control.config not in svc.config_files or not valid_selectors(control, role)):
                    gaps.add("selector/" + role)
    return sorted(gaps)
