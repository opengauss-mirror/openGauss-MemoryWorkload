from __future__ import annotations

from dataclasses import dataclass
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .compatibility import effective_agent_capabilities, required_agent_capabilities, supports_direct_qa
from .judges import SCORER_MANIFEST_LIMIT
from .loader import agent_qa_settings, load_all_skills
from .manifests import (
    AgentManifest,
    BenchmarkManifest,
    MemoryManifest,
    MemoryPluginManifest,
    SmokeManifest,
)
from .paths import PROJECT_ROOT, SKILLS_ROOT
from .protocol import (
    EntryPointRecord,
    MemoryPluginTaskInput,
    MemoryPluginTaskOutput,
    MemoryTaskInput,
    MemoryTaskOutput,
    RenderedTaskInput,
)
from .benchmark_scenario import BenchmarkScenario
from .evaluation_profiles import resolve_evaluation_governance


_adapter_environment: ContextVar[dict[str, str]] = ContextVar(
    "adapter_environment", default={}
)


@contextmanager
def adapter_environment(environment: dict[str, str] | None):
    token = _adapter_environment.set(dict(environment or {}))
    try:
        yield
    finally:
        _adapter_environment.reset(token)


# Keys exported by each deployment adapter. Both point to the endpoints the
# plugin actually uses, so scheduling validates the same binding as execution.
MANAGED_GATEWAYS = {
    "openclaw-ogmemory": ("OGMEM_GATEWAY_CONTAINER", "OGMEM_API_URL"),
    "openclaw-jiuwenmemory": ("JIUWEN_MCP_GATEWAY_CONTAINER", "JIUWENMEMORY_MCP_URL"),
    "openclaw-mem0": ("MEM0_GATEWAY_CONTAINER", "MEM0_SHARED_VECTOR_STORE"),
    "openclaw-memos-local": ("MEMOS_LOCAL_GATEWAY_CONTAINER", None),
    "openclaw-hindsight": ("HINDSIGHT_GATEWAY_CONTAINER", "HINDSIGHT_PLUGIN_API_URL"),
    "openclaw-openviking": ("OPENVIKING_GATEWAY_CONTAINER", "OPENVIKING_PLUGIN_API_URL"),
}


@contextmanager
def sample_runtime_environment(runtime_context, sample, gateway=None):
    import hashlib
    environment = {**_adapter_environment.get(), **(gateway or runtime_context.sample_environments.get(sample, {}))}
    if runtime_context.memory_integration == "agent_plugin":
        plugin_dir = Path(runtime_context.run_dir) / "artifacts" / "sample-runtimes" / hashlib.sha256(sample.encode()).hexdigest()
        plugin_dir.mkdir(parents=True, exist_ok=True)
        environment["MEMORY_BENCH_PLUGIN_RUN_DIR"] = str(plugin_dir)
        if gateway:
            environment["MEMORY_BENCH_POOL_RUN_DIR"] = str(Path(runtime_context.run_dir).resolve())
    with adapter_environment(environment):
        yield


@dataclass(frozen=True)
class RunSkillBundle:
    skills_root: Path
    benchmark: BenchmarkManifest
    agent: AgentManifest
    memory: MemoryManifest | None = None
    memory_plugin: MemoryPluginManifest | None = None

    @property
    def memory_id(self) -> str | None:
        return self.memory.id if self.memory is not None else None

    @property
    def memory_plugin_id(self) -> str | None:
        return self.memory_plugin.id if self.memory_plugin is not None else None


def _manifest_path(kind: str, skill_id: str) -> Path:
    return SKILLS_ROOT / kind / skill_id / "manifest.yaml"


def get_benchmark_manifest(skill_id: str) -> BenchmarkManifest:
    loaded = load_all_skills(SKILLS_ROOT)
    for manifest in loaded["benchmarks"]:
        if manifest.id == skill_id:
            return manifest
    raise FileNotFoundError(f"benchmark skill not found: {skill_id}")


def get_agent_manifest(skill_id: str) -> AgentManifest:
    loaded = load_all_skills(SKILLS_ROOT)
    for manifest in loaded["agents"]:
        if manifest.id == skill_id:
            return manifest
    raise FileNotFoundError(f"agent skill not found: {skill_id}")


def get_memory_manifest(skill_id: str) -> MemoryManifest:
    loaded = load_all_skills(SKILLS_ROOT)
    for manifest in loaded["memories"]:
        if manifest.id == skill_id:
            return manifest
    raise FileNotFoundError(f"memory skill not found: {skill_id}")


def get_memory_plugin_manifest(skill_id: str) -> MemoryPluginManifest:
    loaded = load_all_skills(SKILLS_ROOT)
    for manifest in loaded["memory_plugins"]:
        if manifest.id == skill_id:
            return manifest
    raise FileNotFoundError(f"memory plugin skill not found: {skill_id}")


def get_smoke_manifest(skill_id: str) -> SmokeManifest:
    loaded = load_all_skills(SKILLS_ROOT)
    for manifest in loaded["smokes"]:
        if manifest.id == skill_id:
            return manifest
    raise FileNotFoundError(f"smoke skill not found: {skill_id}")


def _script_for_manifest(manifest_path: Path, relative_script: str) -> Path:
    return manifest_path.parent / relative_script


def run_json_script(
    script_path: Path,
    *,
    args: list[str] | None = None,
    stdin_payload: dict | None = None,
    environment: dict[str, str] | None = None,
    timeout_seconds: float | None = None,
) -> dict:
    cmd = [sys.executable, str(script_path), *(args or [])]
    scoped_environment = {
        **os.environ,
        **_adapter_environment.get(),
        **(environment or {}),
    }
    proc = subprocess.run(
        cmd,
        input=None if stdin_payload is None else json.dumps(stdin_payload),
        text=True,
        capture_output=True,
        check=True,
        env=scoped_environment,
        timeout=timeout_seconds,
    )
    return json.loads(proc.stdout or "{}")


def validate_smoke(skill_id: str) -> dict:
    manifest = get_smoke_manifest(skill_id)
    manifest_path = _manifest_path("smoke", skill_id)
    probe = run_json_script(_script_for_manifest(manifest_path, manifest.entry.probe_builder))
    payload = run_json_script(
        _script_for_manifest(manifest_path, manifest.entry.validator),
        stdin_payload=probe,
    )
    return {"probe": probe, "validation": payload}


def execute_smoke_skill(skill_id: str, run_dir: Path) -> dict[str, Any]:
    manifest = get_smoke_manifest(skill_id)
    manifest_path = _manifest_path("smoke", skill_id)
    probe = run_json_script(
        _script_for_manifest(manifest_path, manifest.entry.probe_builder),
        args=[str(run_dir)],
    )
    validation = run_json_script(
        _script_for_manifest(manifest_path, manifest.entry.validator),
        args=[str(run_dir)],
        stdin_payload=probe,
    )
    report = run_json_script(
        _script_for_manifest(manifest_path, manifest.entry.reporter),
        stdin_payload={
            "probe": probe,
            "validation": validation,
            "manifest": manifest.model_dump(mode="json"),
            "run_dir": str(run_dir),
        },
    )
    return {
        "manifest": manifest.model_dump(mode="json"),
        "probe": probe,
        "validation": validation,
        "report": report,
    }


def validate_benchmark(skill_id: str, source_path: str | None = None) -> dict:
    manifest = get_benchmark_manifest(skill_id)
    if manifest.dataset.get("requires_data_path") and not source_path:
        raise ValueError(f"--data-path is required for benchmark {skill_id}")
    manifest_path = _manifest_path("benchmarks", skill_id)
    script = (
        manifest.entry.validator
        or manifest.entry.scenario_builder
        or manifest.entry.case_builder
        or manifest.entry.task_builder
    )
    if not script:
        raise ValueError(f"benchmark skill {skill_id} has no validator or case_builder/task_builder")
    args = [source_path] if source_path else []
    return run_json_script(_script_for_manifest(manifest_path, script), args=args)


def validate_agent(skill_id: str) -> dict:
    manifest = get_agent_manifest(skill_id)
    manifest_path = _manifest_path("agents", skill_id)
    script = manifest.entry.healthcheck or manifest.entry.runner
    if not script:
        raise ValueError(f"agent skill {skill_id} has no healthcheck or runner")
    return run_json_script(_script_for_manifest(manifest_path, script))


def resolve_run_skill_bundle(
    benchmark_id: str,
    agent_id: str,
    memory_id: str | None = None,
    memory_integration: str = "backend_direct",
    *,
    skills_root: Path = SKILLS_ROOT,
) -> RunSkillBundle:
    loaded = load_all_skills(skills_root)
    benchmark = _find_manifest_by_id(loaded["benchmarks"], benchmark_id, kind="benchmark")
    agent = _find_manifest_by_id(loaded["agents"], agent_id, kind="agent")
    resolved_memory_id = memory_id or str(agent.runtime.get("default_memory_skill", "") or "").strip() or None
    memory = None
    if resolved_memory_id:
        memory = _find_manifest_by_id(loaded["memories"], resolved_memory_id, kind="memory")
    memory_plugin = None
    if memory_integration == "agent_plugin":
        if memory is None:
            raise ValueError("agent_plugin integration requires a memory backend")
        matches = [
            item
            for item in loaded["memory_plugins"]
            if item.agent == agent.id and item.memory == memory.id
        ]
        if not matches:
            raise ValueError(
                f"no memory plugin integration for agent={agent.id!r}, memory={memory.id!r}"
            )
        memory_plugin = matches[0]
    elif memory_integration != "backend_direct":
        raise ValueError(f"unsupported memory integration: {memory_integration}")
    bundle = RunSkillBundle(
        skills_root=skills_root,
        benchmark=benchmark,
        agent=agent,
        memory=memory,
        memory_plugin=memory_plugin,
    )
    _validate_run_skill_bundle(bundle)
    return bundle


_RECALL_ENV_KEYS = {
    "hindsight": (
        "HINDSIGHT_RECALL_BUDGET",
        "HINDSIGHT_RECALL_MAX_TOKENS",
        "HINDSIGHT_RECALL_INCLUDE_CHUNKS",
        "HINDSIGHT_RECALL_MAX_CHUNK_TOKENS",
    ),
    "jiuwenmemory": ("JIUWENMEMORY_TOP_K",),
    "mem0": ("MEM0_TOP_K",),
    "memos": ("MEMOS_TOP_K",),
    "ogmemory": ("OGMEM_COMPOSE_TOKEN_BUDGET",),
    "openviking": ("OPENVIKING_RECALL_LIMIT",),
}


def build_run_contract(
    benchmark_id: str,
    agent_id: str,
    memory_id: str | None = None,
    memory_integration: str = "backend_direct",
    *,
    skills_root: Path = SKILLS_ROOT,
) -> dict[str, Any]:
    bundle = resolve_run_skill_bundle(
        benchmark_id,
        agent_id,
        memory_id,
        memory_integration,
        skills_root=skills_root,
    )
    benchmark = bundle.benchmark
    agent = bundle.agent
    memory = bundle.memory
    memory_plugin = bundle.memory_plugin
    benchmark_execution = benchmark.execution or {}
    memory_runtime = memory.runtime if memory is not None else {}
    memory_ingest = memory.ingest if memory is not None else {}
    memory_recall = memory.recall if memory is not None else {}
    environment = {**os.environ, **_adapter_environment.get()}
    qa_settings = agent_qa_settings(skills_root, agent, environment)
    recall_config = {}
    if memory is not None and memory_integration == "backend_direct":
        # Preserve the runner's environment input, including unset (null).
        recall_config = {key: environment.get(key) for key in _RECALL_ENV_KEYS.get(memory.id, ())}
    memory_completion = memory.completion if memory is not None else {}
    from .judge_handlers import resolve_handler_config
    judge_runtime = resolve_handler_config(
        benchmark.judging or {}, skills_root / "benchmarks" / benchmark.id,
        (benchmark.evaluation or {}).get("primary_metric", "accuracy"))

    return {
        "selection": {
            "benchmark_id": benchmark.id,
            "agent_id": agent.id,
            "memory_id": bundle.memory_id,
            "memory_integration": memory_integration,
            "memory_plugin_id": bundle.memory_plugin_id,
        },
        "execution": {
            "benchmark_mode": benchmark_execution.get("mode"),
            "task_isolation": benchmark_execution.get("task_isolation"),
            "requires_stateful_agent": bool(_agent_requirements(bundle).get("stateful_session")),
            "benchmark_ingest_unit": benchmark_execution.get("ingest_unit"),
            "entrypoints": benchmark_execution.get("entrypoints", {}),
        },
        "agent_runtime": {
            **({"qa": qa_settings} if qa_settings else {}),
            "mode": agent.runtime.get("mode"),
            "protocol_mode": agent.io.get("protocol_mode"),
            "startup_required": bool(agent.lifecycle.get("startup_required")),
            "default_memory_skill": agent.runtime.get("default_memory_skill"),
        },
        "memory_runtime": {
            "enabled": memory is not None,
            "runner": memory.entry.runner if memory is not None else None,
            "supported_actions": memory_runtime.get("actions", []),
            "benchmark_unit": memory_runtime.get("benchmark_unit"),
            "ingest_benchmark_unit": memory_ingest.get("benchmark_unit"),
            "recall_mode": memory_recall.get("mode"),
            **({"recall_config": recall_config} if recall_config else {}),
            "accept_signal": memory_completion.get("accept_signal"),
            "complete_signal": memory_completion.get("complete_signal"),
        },
        "memory_plugin_runtime": {
            "enabled": memory_plugin is not None,
            **({"package": memory_plugin.runtime["package"]}
               if memory_plugin and "package" in memory_plugin.runtime else {}),
            "runner": memory_plugin.entry.runner if memory_plugin is not None else None,
            "actions": memory_plugin.runtime.get("actions", []) if memory_plugin is not None else [],
            "capabilities": memory_plugin.capabilities if memory_plugin is not None else {},
            "phases": memory_plugin.phases if memory_plugin is not None else {},
        },
        "model_dependencies": {
            **agent.model_dependencies,
            **(memory.model_dependencies if memory is not None else {}),
        },
        "judge_runtime": judge_runtime,
        "evaluation": dict(benchmark.evaluation),
        "evaluation_validity": {
            "minimum_coverage": float(benchmark.evaluation.get("minimum_coverage", 1.0)),
            "minimum_checkpoint_ready_rate": float(
                benchmark.evaluation.get("minimum_checkpoint_ready_rate", 1.0)
            ),
            "maximum_runtime_failure_rate": float(
                benchmark.evaluation.get("maximum_runtime_failure_rate", 0.0)
            ),
        },
        "version_targets": {
            "benchmark": [target.model_dump(mode="json") for target in benchmark.version_policy.targets],
            "agent": [target.model_dump(mode="json") for target in agent.version_policy.targets],
            "memory": [target.model_dump(mode="json") for target in memory.version_policy.targets] if memory else [],
        },
    }


def build_benchmark_tasks(
    skill_id: str,
    source_path: str | None = None,
    memory_integration: str = "backend_direct",
    session_namespace: str | None = None,
) -> dict:
    manifest = get_benchmark_manifest(skill_id)
    manifest_path = _manifest_path("benchmarks", skill_id)
    builder = manifest.entry.case_builder or manifest.entry.task_builder
    if not builder:
        raise ValueError(f"benchmark skill {skill_id} has no case_builder or task_builder")
    args = [source_path] if source_path else []
    if memory_integration != "backend_direct":
        args.extend(["--memory-integration", memory_integration])
        if session_namespace:
            args.extend(["--session-namespace", session_namespace])
    return run_json_script(_script_for_manifest(manifest_path, builder), args=args)


def build_benchmark_scenario(skill_id: str, source_path: str | None = None) -> BenchmarkScenario:
    manifest = get_benchmark_manifest(skill_id)
    if manifest.dataset.get("requires_data_path") and not source_path:
        raise ValueError(f"--data-path is required for benchmark {skill_id}")
    manifest_path = _manifest_path("benchmarks", skill_id)
    builder = manifest.entry.scenario_builder
    if not builder:
        raise ValueError(f"benchmark skill {skill_id} has no scenario_builder")
    args = [source_path] if source_path else []
    payload = run_json_script(_script_for_manifest(manifest_path, builder), args=args)
    scenario = BenchmarkScenario.model_validate(payload)
    resolve_evaluation_governance(manifest, scenario)
    return scenario


def build_cases_from_source(
    skill_id: str,
    source_path: str | None = None,
    memory_integration: str = "backend_direct",
    session_namespace: str | None = None,
) -> dict:
    return build_benchmark_tasks(
        skill_id,
        source_path,
        memory_integration,
        session_namespace,
    )


def run_agent_task(skill_id: str, rendered_input: RenderedTaskInput, *,
                   environment: dict[str, str] | None = None,
                   timeout_seconds: float | None = None) -> dict:
    manifest = get_agent_manifest(skill_id)
    manifest_path = _manifest_path("agents", skill_id)
    if not manifest.entry.runner:
        raise ValueError(f"agent skill {skill_id} has no runner")
    return run_json_script(
        _script_for_manifest(manifest_path, manifest.entry.runner),
        stdin_payload=rendered_input.model_dump(),
        **({"environment": environment} if environment is not None else {}),
        **({"timeout_seconds": timeout_seconds} if timeout_seconds is not None else {}),
    )


def validate_sample_identities(context, skill_id, sample_scopes, *, managed_gateway=None):
    """Run an optional skill-local preflight before scheduling any sample writes."""
    if not skill_id or Path(skill_id).name != skill_id or skill_id in {".", ".."}:
        raise ValueError("Invalid skill ID for sample isolation")
    kind = "memory_plugins" if context.memory_integration == "agent_plugin" else "memories"
    script = _manifest_path(kind, skill_id).parent / "scripts" / "sample_identity.py"
    if not script.is_file():
        return
    owners = {}
    for sample, scopes in sample_scopes.items():
        try:
            payload = run_json_script(script, stdin_payload={"scopes": sorted(scopes)},
                                      environment=managed_gateway or context.sample_environments.get(sample, {}), timeout_seconds=60)
        except (subprocess.SubprocessError, ValueError) as exc:
            raise ValueError(f"{skill_id} memory identity preflight failed for sample {sample}") from exc
        identities = payload.get("identities")
        if not isinstance(identities, list) or not identities or not all(
                isinstance(item, str) and item for item in identities):
            raise ValueError(f"{skill_id} returned invalid sample identities for {sample}")
        for identity in identities:
            other = owners.setdefault(identity, sample)
            if other != sample:
                raise ValueError(f"{skill_id} samples {other} and {sample} share a memory identity")


def run_memory_task(
    skill_id: str,
    request: MemoryTaskInput,
    *,
    timeout_seconds: float | None = None,
    environment: dict[str, str] | None = None,
) -> MemoryTaskOutput:
    manifest = get_memory_manifest(skill_id)
    manifest_path = _manifest_path("memories", skill_id)
    if not manifest.entry.runner:
        raise ValueError(f"memory skill {skill_id} has no runner")
    try:
        payload = run_json_script(
            _script_for_manifest(manifest_path, manifest.entry.runner),
            stdin_payload=request.model_dump(mode="json"),
            timeout_seconds=timeout_seconds,
            **({"environment": environment} if environment is not None else {}),
        )
    except json.JSONDecodeError as exc:
        raise ValueError(f"memory skill {skill_id} runner returned invalid JSON") from exc
    try:
        result = MemoryTaskOutput.model_validate(
            _bind_operation_context(_normalize_runtime_error(payload), request)
        )
    except ValidationError as exc:
        raise ValueError(f"memory skill {skill_id} runner returned invalid response") from exc
    _validate_memory_action_output(request.action, result)
    return result


def run_memory_plugin_task(
    skill_id: str,
    request: MemoryPluginTaskInput,
    *,
    environment: dict[str, str] | None = None,
    timeout_seconds: float | None = None,
) -> MemoryPluginTaskOutput:
    plugin_dir = _adapter_environment.get().get("MEMORY_BENCH_PLUGIN_RUN_DIR")
    if plugin_dir:
        request = request.model_copy(update={"runtime_context":
            request.runtime_context.model_copy(update={"run_dir": plugin_dir})})
    manifest = get_memory_plugin_manifest(skill_id)
    manifest_path = _manifest_path("memory_plugins", skill_id)
    if not manifest.entry.runner:
        raise ValueError(f"memory plugin skill {skill_id} has no runner")
    try:
        payload = run_json_script(
            _script_for_manifest(manifest_path, manifest.entry.runner),
            stdin_payload=request.model_dump(mode="json"),
            **({"environment": environment} if environment is not None else {}),
            **({"timeout_seconds": timeout_seconds} if timeout_seconds is not None else {}),
        )
    except json.JSONDecodeError as exc:
        raise ValueError(f"memory plugin skill {skill_id} runner returned invalid JSON") from exc
    try:
        result = MemoryPluginTaskOutput.model_validate(
            _bind_operation_context(_normalize_runtime_error(payload), request)
        )
    except ValidationError as exc:
        raise ValueError(f"memory plugin skill {skill_id} runner returned invalid response") from exc
    _validate_memory_plugin_action_output(request.action, result)
    return result


def _nested_value(payload: dict[str, Any], path: str) -> Any:
    current: Any = payload
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _normalize_runtime_error(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    if normalized.get("status") != "failed" and normalized.get("state") != "failed":
        return normalized
    error = normalized.get("error", {})
    error = dict(error) if isinstance(error, dict) else {}
    error_type = str(error.get("type") or "runtime_error")
    error.setdefault("type", error_type)
    error.setdefault("code", error_type.lower())
    error.setdefault("category", "runtime")
    error.setdefault("retryable", False)
    error.setdefault("message", "runtime operation failed")
    normalized["error"] = error
    return normalized


def _bind_operation_context(
    payload: dict[str, Any], request: MemoryTaskInput | MemoryPluginTaskInput
) -> dict[str, Any]:
    normalized = dict(payload)
    operation = normalized.get("operation", {})
    operation = dict(operation) if isinstance(operation, dict) else {}
    if request.checkpoint_id:
        operation.setdefault("checkpoint_id", request.checkpoint_id)
    if request.scope_id:
        operation.setdefault("scope_id", request.scope_id)
    normalized["operation"] = operation
    output = normalized.get("output", {})
    output = dict(output) if isinstance(output, dict) else {}
    nested_operation = output.get("operation")
    if isinstance(nested_operation, dict):
        merged = dict(nested_operation)
        merged.update(operation)
        output["operation"] = merged
    normalized["output"] = output
    return normalized


def _require_runtime_fields(kind: str, action: str, payload: dict[str, Any], fields: set[str]) -> None:
    missing = sorted(field for field in fields if _nested_value(payload, field) in (None, ""))
    if missing:
        raise ValueError(
            f"{kind} action {action!r} returned incomplete response; missing: {', '.join(missing)}"
        )


def _validate_memory_action_output(action: str, result: MemoryTaskOutput) -> None:
    if result.status != "ok":
        return
    if action == "recall":
        if not isinstance(result.output.get("evidence_text"), str):
            raise ValueError("memory action 'recall' requires string output.evidence_text")
        return
    required = {
        "ingest": {"operation.session_id"},
        "flush": {"operation.task_id"},
        "status": {"state"},
    }.get(action, set())
    _require_runtime_fields("memory", action, result.model_dump(mode="json"), required)


def _validate_memory_plugin_action_output(action: str, result: MemoryPluginTaskOutput) -> None:
    if result.status != "ok":
        return
    if (action == "flush" and result.state == "completed"
            and result.operation.get("state") == "completed"
            and result.output.get("compacted") is True
            and result.output.get("completed") is True):
        return
    required = {
        "commit": {"operation.task_id"},
        "flush": {"operation.task_id"},
        "wait_ready": {"state"},
        "wait_settle": {"state"},
    }.get(action, set())
    _require_runtime_fields(
        "memory plugin", action, result.model_dump(mode="json"), required
    )


def score_benchmark_run(skill_id: str, run_dir: Path, source_path: str | None = None) -> dict:
    manifest = get_benchmark_manifest(skill_id)
    manifest_path = _manifest_path("benchmarks", skill_id)
    if not manifest.entry.scorer:
        raise ValueError(f"benchmark skill {skill_id} has no scorer")
    args = [str(run_dir)]
    if source_path:
        args.append(source_path)
    # Keep scorer imports on the same Workload version as the invoking CLI.
    pythonpath = os.pathsep.join(filter(None, [
        str(Path(__file__).resolve().parents[1]), os.environ.get("PYTHONPATH")]))
    environment = {
        "PYTHONPATH": pythonpath,
        SCORER_MANIFEST_LIMIT: json.dumps(manifest.judging.get("max_tokens")),
    }
    return run_json_script(_script_for_manifest(manifest_path, manifest.entry.scorer),
                           args=args, environment=environment)



def classify_entrypoint(entry: dict[str, Any]) -> str:
    if entry.get("external_runner"):
        return "external_runner"
    if entry.get("case_builder") or entry.get("task_builder"):
        return "case_builder"
    if entry.get("scenario_builder"):
        return "scenario_builder"
    return "unknown"


def resolve_benchmark_entrypoint(skill_id: str, entrypoint_id: str | None = None) -> EntryPointRecord:
    manifest = get_benchmark_manifest(skill_id)
    manifest_path = _manifest_path("benchmarks", skill_id)

    if entrypoint_id:
        configured = manifest.execution.get("entrypoints", {}).get(entrypoint_id, {})
        kind = classify_entrypoint(configured)
        if kind == "external_runner":
            script_path = manifest_path.parent / configured["external_runner"]
            command = _command_for_script(script_path)
            return EntryPointRecord(
                entrypoint_id=entrypoint_id,
                entrypoint_kind="external_runner",
                command=command,
                metadata=configured,
            )
        raise ValueError(f"unsupported benchmark entrypoint: {skill_id}:{entrypoint_id}")

    if manifest.entry.scenario_builder:
        return EntryPointRecord(
            entrypoint_id="default",
            entrypoint_kind="scenario_builder",
            command=[
                sys.executable,
                str(_script_for_manifest(manifest_path, manifest.entry.scenario_builder)),
            ],
        )
    builder = manifest.entry.case_builder or manifest.entry.task_builder
    if not builder:
        raise ValueError(f"benchmark skill {skill_id} has no case_builder/task_builder")
    return EntryPointRecord(
        entrypoint_id="default",
        entrypoint_kind="case_builder",
        command=[sys.executable, str(_script_for_manifest(manifest_path, builder))],
    )


def _command_for_script(script_path: Path) -> list[str]:
    if script_path.suffix == ".py":
        return [sys.executable, str(script_path)]
    if script_path.suffix == ".sh":
        return ["bash", str(script_path)]
    return [str(script_path)]


def execute_external_runner(
    entrypoint: EntryPointRecord,
    *,
    env: dict[str, str],
    cwd: Path | None = None,
) -> dict[str, Any]:
    proc = subprocess.run(
        entrypoint.command,
        text=True,
        capture_output=True,
        env=env,
        cwd=str(cwd or PROJECT_ROOT),
        check=False,
    )
    return {
        "status": "passed" if proc.returncode == 0 else "failed",
        "exit_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def _find_manifest_by_id(manifests: list[Any], skill_id: str, *, kind: str) -> Any:
    for manifest in manifests:
        if manifest.id == skill_id:
            return manifest
    raise FileNotFoundError(f"{kind} skill not found: {skill_id}")


def _agent_requirements(bundle: RunSkillBundle) -> dict:
    required = required_agent_capabilities(
        bundle.benchmark.requirements, bundle.agent, bundle.memory, bundle.memory_plugin
    )
    if bundle.benchmark.execution.get("requires_stateful_agent"):
        required["stateful_session"] = True
    return required


def _validate_run_skill_bundle(bundle: RunSkillBundle) -> None:
    if (bundle.memory_plugin is None and "direct_qa_backends" in bundle.agent.capabilities
            and not supports_direct_qa(bundle.agent, bundle.memory)):
        supported = ", ".join(bundle.agent.capabilities["direct_qa_backends"])
        raise ValueError(f"agent {bundle.agent.id} requires one of these direct backends: {supported}")
    benchmark_execution = bundle.benchmark.execution or {}
    required = _agent_requirements(bundle)
    protocol_mode = str(bundle.agent.io.get("protocol_mode", "") or "")
    capabilities = effective_agent_capabilities(bundle.agent)
    if required.get("stateful_session") and not capabilities["stateful_session"]:
        raise ValueError(
            f"benchmark {bundle.benchmark.id} requires stateful agent, "
            f"but agent {bundle.agent.id} protocol_mode={protocol_mode!r}"
        )

    if required.get("multi_turn") and not capabilities.get("multi_turn"):
        raise ValueError(f"benchmark {bundle.benchmark.id} requires multi_turn agent")

    memory_requirements = bundle.benchmark.requirements.get("memory", {})
    required_actions = {str(item) for item in memory_requirements.get("actions", [])}
    required_protocols = {
        str(item) for item in memory_requirements.get("raw_request_protocols", [])
    }

    if bundle.memory is None:
        if required_actions or required_protocols:
            raise ValueError(f"benchmark {bundle.benchmark.id} requires a memory backend")
        return

    available_protocols = {
        str(item)
        for item in bundle.memory.capabilities.get("raw_request_protocols", [])
    }
    missing_protocols = sorted(required_protocols - available_protocols)
    if missing_protocols:
        raise ValueError(
            f"memory {bundle.memory.id} does not support raw request protocols: "
            + ", ".join(missing_protocols)
        )

    available_actions = {
        str(item) for item in bundle.memory.capabilities.get("actions", [])
    }
    missing_actions = sorted(required_actions - available_actions)
    if missing_actions:
        raise ValueError(
            f"memory {bundle.memory.id} does not support memory actions: "
            + ", ".join(missing_actions)
        )

    benchmark_ingest_unit = str(benchmark_execution.get("ingest_unit", "") or "").strip()
    memory_runtime_unit = str(bundle.memory.runtime.get("benchmark_unit", "") or "").strip()
    memory_ingest_unit = str(bundle.memory.ingest.get("benchmark_unit", "") or "").strip()

    if benchmark_ingest_unit and memory_runtime_unit and benchmark_ingest_unit != memory_runtime_unit:
        raise ValueError(
            f"benchmark {bundle.benchmark.id} ingest_unit={benchmark_ingest_unit!r} "
            f"but memory {bundle.memory.id} runtime.benchmark_unit={memory_runtime_unit!r}"
        )
    if benchmark_ingest_unit and memory_ingest_unit and benchmark_ingest_unit != memory_ingest_unit:
        raise ValueError(
            f"benchmark {bundle.benchmark.id} ingest_unit={benchmark_ingest_unit!r} "
            f"but memory {bundle.memory.id} ingest.benchmark_unit={memory_ingest_unit!r}"
        )
