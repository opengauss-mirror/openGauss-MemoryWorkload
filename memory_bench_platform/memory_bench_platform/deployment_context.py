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
from .paths import SKILLS_ROOT

SCHEMA = "deployment-context.schema.json"
CONTEXT = "records/deployment_context.json"
_SHA = re.compile(r"^[a-f0-9]{64}$")


def _model_identifier(value):
    return (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:@+-]{0,255}", value)
        and not value.startswith(("sk-", "Bearer", "eyJ"))
    )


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
        service = combo.agent_services()[0] if control.service == "agent" else "memory"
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
                    or not all(_model_identifier(value) for value in values.values())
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


def build_deployment_context(
    state, config, group, combination, *, execution, model_mode, declared_policy
):
    resolve_model_mode(group, combination, model_mode)
    if declared_policy is not None:
        validate_definition(declared_policy, "compare-result.schema.json", "policy")
    services = _services(group, combination)
    rendered = _rendered_configs(state, group, services)
    config_hashes = {key: digest for key, (_, digest) in rendered.items()}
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
            agent_replicas=len(combination.agent_services()),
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


def native_execution_protocol(
    context, *, cases, steps, execution, run_contract, entrypoint, profiling, trace,
    client_environments=None,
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
    implementations.update(
        {
            "platform/" + p.relative_to(package).as_posix(): hash_dataset(p)
            for p in sorted(package.rglob("*.py"))
            if "__pycache__" not in p.parts
        }
    )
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
    if judge_runtime:
        from .judges import _judge_env

        _, model = _judge_env(judge_runtime, "model", "MEMORY_BENCH_JUDGE_MODEL")
        _, endpoint = _judge_env(
            judge_runtime, "base_url", "MEMORY_BENCH_JUDGE_BASE_URL"
        )
        settings = dict(
            api_format=judge_runtime.get("api_format") or "openai",
            max_tokens=int(
                judge_runtime.get("max_tokens")
                or os.environ.get("MEMORY_BENCH_JUDGE_MAX_TOKENS", "256")
            ),
            endpoint_sha256=sha256_json(endpoint) if endpoint else None,
        )
        judge = dict(
            provider_class=settings["api_format"],
            model_id=model or None,
            revision=None,
            settings_sha256=sha256_json(settings),
            status="unverified",
        )
        if model and not _model_identifier(model):
            judge["model_id"] = None
        try:
            validate_definition(judge, SCHEMA, "model")
        except ValueError:
            judge.update(provider_class=None, model_id=None)
        quality["judge"] = judge
    measurement = protocol["measurement"]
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
            "execution": execution.model_dump(mode="json"),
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
