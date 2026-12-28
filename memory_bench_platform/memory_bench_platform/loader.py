from __future__ import annotations

import hashlib
import re
from pathlib import Path

import yaml

from .manifests import (
    AgentManifest,
    BenchmarkManifest,
    MemoryManifest,
    MemoryPluginManifest,
    SmokeManifest,
    TraceManifest,
)


def _load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load_benchmark_skill(skills_root: Path, benchmark_id: str) -> BenchmarkManifest:
    manifest_path = skills_root / "benchmarks" / benchmark_id / "manifest.yaml"
    return BenchmarkManifest.model_validate(_load_yaml(manifest_path))


def load_agent_skill(skills_root: Path, agent_id: str) -> AgentManifest:
    manifest_path = skills_root / "agents" / agent_id / "manifest.yaml"
    return AgentManifest.model_validate(_load_yaml(manifest_path))


def public_model_identifier(value) -> bool:
    return (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:@+-]{0,255}", value)
        and not value.startswith(("sk-", "Bearer", "eyJ"))
    )


def agent_qa_settings(skills_root: Path, agent: AgentManifest, env) -> dict:
    """Resolve only public QA inputs shared by the runner, contract and comparison."""
    qa = agent.runtime.get("qa")
    if not qa:
        return {}
    key = qa["model_env"]
    if key not in agent.behavior_env:
        raise ValueError("QA model must be declared in behavior_env")
    model = env.get(key) or qa["default_model"]
    if not public_model_identifier(model) or "://" in model:
        raise ValueError(f"Expected a public model ID in {key}")
    if "patch" not in qa:
        return {"model_id": model}
    root = (skills_root / "agents" / agent.id).resolve()
    patch = (root / qa["patch"]).resolve()
    if not patch.is_relative_to(root) or not patch.is_file():
        raise ValueError("Invalid Agent QA patch")
    return {"model_id": model, "patch_sha256": hashlib.sha256(patch.read_bytes()).hexdigest()}


def load_smoke_skill(skills_root: Path, smoke_id: str) -> SmokeManifest:
    manifest_path = skills_root / "smoke" / smoke_id / "manifest.yaml"
    return SmokeManifest.model_validate(_load_yaml(manifest_path))


def load_memory_skill(skills_root: Path, memory_id: str) -> MemoryManifest:
    manifest_path = skills_root / "memories" / memory_id / "manifest.yaml"
    return MemoryManifest.model_validate(_load_yaml(manifest_path))


def load_memory_plugin_skill(skills_root: Path, plugin_id: str) -> MemoryPluginManifest:
    manifest_path = skills_root / "memory_plugins" / plugin_id / "manifest.yaml"
    return MemoryPluginManifest.model_validate(_load_yaml(manifest_path))


def load_trace_skill(skills_root: Path, trace_id: str) -> TraceManifest:
    manifest_path = skills_root / "traces" / trace_id / "manifest.yaml"
    return TraceManifest.model_validate(_load_yaml(manifest_path))


def load_all_skills(skills_root: Path) -> dict[str, list]:
    benchmarks = []
    agents = []
    memories = []
    memory_plugins = []
    smokes = []
    traces = []
    for manifest_path in sorted((skills_root / "benchmarks").glob("*/manifest.yaml")):
        benchmarks.append(BenchmarkManifest.model_validate(_load_yaml(manifest_path)))
    for manifest_path in sorted((skills_root / "agents").glob("*/manifest.yaml")):
        agents.append(AgentManifest.model_validate(_load_yaml(manifest_path)))
    memory_root = skills_root / "memories"
    if memory_root.exists():
        for manifest_path in sorted(memory_root.glob("*/manifest.yaml")):
            memories.append(MemoryManifest.model_validate(_load_yaml(manifest_path)))
    memory_plugin_root = skills_root / "memory_plugins"
    if memory_plugin_root.exists():
        for manifest_path in sorted(memory_plugin_root.glob("*/manifest.yaml")):
            memory_plugins.append(MemoryPluginManifest.model_validate(_load_yaml(manifest_path)))
    smoke_root = skills_root / "smoke"
    if smoke_root.exists():
        for manifest_path in sorted(smoke_root.glob("*/manifest.yaml")):
            smokes.append(SmokeManifest.model_validate(_load_yaml(manifest_path)))
    trace_root = skills_root / "traces"
    if trace_root.exists():
        for manifest_path in sorted(trace_root.glob("*/manifest.yaml")):
            traces.append(TraceManifest.model_validate(_load_yaml(manifest_path)))
    return {
        "benchmarks": benchmarks,
        "agents": agents,
        "memories": memories,
        "memory_plugins": memory_plugins,
        "smokes": smokes,
        "traces": traces,
    }
