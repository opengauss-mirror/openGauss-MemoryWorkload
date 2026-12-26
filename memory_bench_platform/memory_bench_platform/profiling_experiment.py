"""Owned deployment → run → offline analysis orchestration."""
from __future__ import annotations

import json
import hashlib
import os
import platform
import shutil
import uuid
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .deployment_config import load_deployment, resolve_groups
from .deployment_lifecycle import deploy, disposable_ogmemory, status, undeploy
from .deployment_run import (run_deployment, planned_attempt, reserve_run_directories,
                             release_run_directories)
from .deployment_store import DeploymentStore, deployment_identity
from .profiling_config import load_profiling_config
from .flywheel.compare import CompareOptions, run_compare
from .flywheel.schema import sha256_json



@dataclass(frozen=True)
class ExperimentResult:
    archive_dir: Path
    status: str
    owned_deployment: bool
    suite_dir: Path | None
    suite_dirs: tuple[Path, ...] = ()


def _freeze_comparison(config, cwd, archive, confirm_of):
    """Freeze policy before measurements; exact workload lookup remains offline."""
    from .flywheel import archive as frozen, baseline
    from .deployment_context import hash_dataset, resolve_model_mode

    policies = {c.id: deepcopy(config.experiment.comparison_policy) for c in config.combinations}
    files = {}
    if confirm_of is not None:
        source = Path(confirm_of)
        if not source.is_absolute():
            source = cwd / source
        document, groups, options, files = frozen._load_archive(source)
        frozen._assert_computed(document, groups, options)
        if document["role"] != "discovery" or document["combinations"].keys() != policies.keys():
            raise ValueError("invalid_confirmation_groups")
        selected = {name: row["comparison_policy"] for name, row in document["combinations"].items()}
        if any(policy is None for policy in selected.values()):
            raise ValueError("confirmation_policy_missing")
        destination = archive / "inputs/discovery"
        baseline_dir = None
    else:
        registry = baseline.resolve_baseline_dir(cwd)
        records = []
        benchmarks = {c.benchmark for c in config.combinations}
        for path in sorted(registry.glob("*.json")):
            if any(path.name.startswith(b + "-") for b in benchmarks):
                record, data = baseline._read_baseline(registry, path.stem)
                if record is not None:
                    records.append((path.name, record, data))
        selected = {}
        for group in resolve_groups(config):
            for combo in group.combinations:
                shared = config.shared_memory_instances.get(combo.memory_instance)
                scope = dict(benchmark_id=combo.benchmark,
                    dataset_sha256=hash_dataset(group.source_root / combo.data_path),
                    hardware_profile=config.hardware_profile,
                    model_mode=resolve_model_mode(group, combo, config.experiment.model_mode),
                    memory_integration=combo.memory_integration,
                    topology=dict(agent=combo.agent, memory=shared.memory if shared else combo.memory,
                        agent_replicas=len(combo.agent_services()) or None, gateway_pool=combo.gateway_pool,
                        vector=shared.vector if shared else combo.vector,
                        graph=shared.graph if shared else combo.graph,
                        mock=combo.mock or (shared.mock if shared else None)))
                matches = [(name, record, data) for name, record, data in records
                           if all(record["workload"].get(k) == v for k, v in scope.items())]
                distinct = {record["policy_sha256"] for _, record, _ in matches}
                if len(distinct) > 1:
                    raise ValueError("ambiguous_baseline_policy")
                if matches:
                    selected[combo.id] = matches[0][1]["comparison_policy"]
                    files.update({name: data for name, _, data in matches})
        destination = baseline_dir = archive / "inputs/baselines"
    for name, policy in selected.items():
        if policies[name] is not None and policies[name] != policy:
            raise ValueError("experiment_policy_mismatch")
        policies[name] = deepcopy(policy)
    destination.mkdir(parents=True)
    for name, data in files.items():
        path = frozen._path(destination, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return policies, baseline_dir, destination if confirm_of is not None else None


def run_experiment(config_path: Path, profiling_path: Path | None, cwd: Path, docker, *,
                   pressure_test: str | None = None,
                   cleanup_owned_deployment: bool = False,
                   repeat: int | None = None, compare_baseline: bool | None = None,
                   confirm_of: Path | None = None) -> ExperimentResult:
    if pressure_test is not None:
        raise ValueError("--pressure-test requires the separate multi-agent pressure implementation")
    config_path = config_path.resolve()
    profiling_path = profiling_path.resolve() if profiling_path else None
    config = load_deployment(config_path)
    disposable = disposable_ogmemory(config)
    if config.experiment.model_controls:
        from .deployment_context import preflight_controls
        gaps = preflight_controls(config)
        if gaps:
            raise ValueError("pre_deploy: " + ", ".join(gaps))
    repeat = config.experiment.repeat if repeat is None else repeat
    compare_baseline = config.experiment.compare_baseline if compare_baseline is None else compare_baseline
    if type(repeat) is not int or repeat < 1:
        raise ValueError("repeat must be a positive integer")
    if type(compare_baseline) is not bool:
        raise ValueError("compare_baseline must be a boolean")
    if confirm_of is not None and not compare_baseline:
        raise ValueError("confirm_of requires compare_baseline")
    if compare_baseline and not config.hardware_profile:
        raise ValueError("hardware_profile_required")
    cleanup_owned_deployment = cleanup_owned_deployment or config.experiment.cleanup_owned_deployment
    profile = load_profiling_config(profiling_path) if profiling_path else None
    if profile and profile.mode == "required" and profile.hardware.stat != "off" and (
            platform.system() != "Linux" or shutil.which("perf") is None):
        raise RuntimeError("required perf is unavailable on this host")

    archive = cwd / "runs" / "experiments" / f"{config.name}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
    archive.mkdir(parents=True, mode=0o700)
    archive.chmod(0o700)
    token = uuid.uuid4().hex[:16]
    attempts = [planned_attempt(f"experiment-{token}-{r}-{c.id}", c.id, r)
                for r in range(1, repeat + 1) for c in config.combinations]
    policy = config.experiment.comparison_policy
    payload = {"schema": "profiling-experiment/2", "deployment": config.name,
               "status": "running", "owned_deployment": False, "repeat": repeat,
               "attempts": attempts, "comparison_policy": policy,
               "policy_sha256": sha256_json(policy) if policy else None,
               "suite_dir": None, "suite_dirs": [], "steps": []}

    def record(step: str, state: str, **details) -> None:
        payload["steps"].append({"step": step, "state": state, **details})
        if state == "failed":
            payload["status"] = "failed"
        persist()

    def persist():
        temporary = archive / ".experiment.json.tmp"
        temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(temporary, archive / "experiment.json")

    def archive_logs():
        # Preserve container evidence before removing owned services. Archives are
        # private; raw service logs may contain model inputs or credentials.
        if owned and hasattr(docker, "container_logs"):
            details = {"round": owned_round} if disposable and repeat > 1 else {}
            try:
                log_store = DeploymentStore(cwd)
                log_store.acquire_lock(config.name)
                try:
                    deployed = log_store.read(config.name)
                    if deployment_identity(deployed) != expected_deployment:
                        raise ValueError("experiment_deployment_changed")
                    directory = archive
                    if disposable and repeat > 1:
                        directory = archive / f"round-{owned_round}"
                        directory.mkdir(mode=0o700)
                    failures = []
                    for group, services in deployed.containers.items():
                        for service, cid in services.items():
                            try:
                                contents = docker.container_logs(cid)
                            except Exception as exc:
                                failures.append(dict(group=group, service=service, error_type=type(exc).__name__))
                                continue
                            log = directory / f"{group}-{service}.log"
                            with os.fdopen(os.open(log, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "w") as stream:
                                stream.write(contents)
                finally:
                    log_store.release_lock(config.name)
                if failures:
                    record("logs", "unavailable", error_type=failures[0]["error_type"],
                           failed_services=failures, **details)
                else:
                    record("logs", "completed", **details)
            except Exception as exc:
                record("logs", "unavailable", error_type=type(exc).__name__, **details)

    owned = False
    owned_round = 1
    suite_dir = None
    expected_deployment = None
    reserved_runs = {}
    try:
        record("create", "completed")
        policies = {c.id: deepcopy(policy) for c in config.combinations}
        baseline_dir, frozen_confirmation = None, None
        if compare_baseline:
            policies, baseline_dir, frozen_confirmation = _freeze_comparison(config, cwd, archive, confirm_of)
        common = next(iter(policies.values()))
        if not all(value == common for value in policies.values()):
            common = None
        payload.update(comparison_policies=policies,
                       policy_sha256_by_combination={name: sha256_json(value) if value else None
                                                    for name, value in policies.items()},
                       comparison_policy=common, policy_sha256=sha256_json(common) if common else None)
        persist()
        reserved_runs = reserve_run_directories(cwd, attempts)
        store = DeploymentStore(cwd)
        if store.directory(config.name).exists():
            if config.experiment.fresh:
                raise RuntimeError("fresh experiment requires an absent deployment; undeploy the previous owned environment first")
            deployed = store.read(config.name)
            if (Path(deployed.config_path).resolve() != config_path or
                    deployed.config_sha256 != hashlib.sha256(config_path.read_bytes()).hexdigest()):
                raise RuntimeError("deployment config mismatch: supplied YAML differs from deployed YAML")
            record("deploy", "reused")
        else:
            deployed = deploy(config_path, cwd, docker)
            owned = True
            payload["owned_deployment"] = True
            record("deploy", "completed")
        expected_deployment = deployment_identity(deployed)
        checked = status(config.name, cwd, docker)
        if not checked.ready:
            raise RuntimeError("deployment is not ready: " + "; ".join(checked.drift))
        if deployment_identity(checked.state) != expected_deployment:
            raise ValueError("experiment_deployment_changed")
        record("verify", "completed")
        suite_dirs = []
        accounting = {"owned_experiment": True} if owned and cleanup_owned_deployment else {}
        if accounting and repeat > 1:
            accounting["usage_scope"] = archive
        for round_number in range(1, repeat + 1):
            if disposable and round_number > 1:
                archive_logs()
                undeploy(config.name, cwd, docker, expected_deployment=expected_deployment)
                owned = False
                deployed = deploy(config_path, cwd, docker)
                owned = True
                owned_round = round_number
                expected_deployment = deployment_identity(deployed)
                checked = status(config.name, cwd, docker)
                if not checked.ready or deployment_identity(checked.state) != expected_deployment:
                    raise ValueError("replacement_deployment_unverified")
                record("replace", "completed", round=round_number)
            selected = [a for a in attempts if a["round"] == round_number]
            before = set((cwd / "runs").glob(f"{config.name}-*/suite_summary.json"))
            try:
                rc = run_deployment(config.name, cwd, None, docker,
                    profiling_config=profiling_path, attempts=selected, on_attempt=persist,
                    comparison_policies=policies, expected_deployment=expected_deployment,
                    reserved_runs=reserved_runs,
                    **accounting)
            finally:
                summaries = set()
                selected_ids = {a["run_id"] for a in selected}
                for candidate in set((cwd / "runs").glob(f"{config.name}-*/suite_summary.json")) - before:
                    try:
                        run_ids = {c["run_id"] for c in
                                   json.loads(candidate.read_text(encoding="utf-8")).get("combinations", [])}
                    except (OSError, ValueError, TypeError, KeyError, AttributeError):
                        continue
                    if run_ids == selected_ids:
                        summaries.add(candidate)
                if len(summaries) == 1:
                    summary_path = summaries.pop()
                    suite_dirs.append(summary_path.parent)
                    suite_dir = suite_dirs[0]
                    payload.update(suite_dir=str(suite_dir), suite_dirs=[p.relative_to(cwd).as_posix() for p in suite_dirs])
                    persist()
                else:
                    summary_path = None
            if summary_path is None:
                raise RuntimeError("suite summary is missing or ambiguous")
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            combinations = summary.get("combinations", [])
            if not combinations:
                raise RuntimeError("suite has no combinations")
            if {c["run_id"] for c in combinations} != {a["run_id"] for a in selected}:
                raise RuntimeError("suite has unplanned or missing combinations")
            record("run", "completed" if rc == 0 else "failed", round=round_number, return_code=rc)
            for combination in combinations:
                child = cwd / "runs" / combination["run_id"]
                if combination.get("analysis_error_type"):
                    record("analyze", "unavailable", run_id=combination["run_id"], reason="archive_analysis_failed")
                elif all((child / name).is_file() for name in
                       ("run.json", "reports/summary.json", "reports/case_results.json")):
                    # run_deployment already analyzed this archive and recorded failures.
                    record("analyze", "completed", run_id=combination["run_id"])
                elif combination.get("status") == "passed":
                    raise RuntimeError("completed combination has no run archive")
                else:
                    record("analyze", "unavailable", run_id=combination["run_id"], reason="incomplete_run_archive")
            if rc == 130:
                break
        payload["status"] = ("completed" if all(
            a["status"] in ("passed", "completed") and a["failure_kind"] is None for a in attempts)
            and payload["status"] != "failed" else "failed")
        persist()
        if compare_baseline:
            try:
                compared = run_compare([], [archive], cwd=cwd, options=CompareOptions(),
                    against_baseline=True, baseline_dir=baseline_dir, confirm_of=frozen_confirmation)
                verdict = json.loads((compared / "compare.json").read_text())["total_verdict"]
                payload["comparison"] = dict(status="completed", directory=str(compared), verdict=verdict)
                record("compare", "completed")
            except Exception as exc:
                payload["comparison"] = dict(status="failed", error_type=type(exc).__name__)
                record("compare", "unavailable")
    except BaseException as exc:
        record("experiment", "failed", error_type=type(exc).__name__)
        raise
    finally:
        try:
            archive_logs()
            if owned and cleanup_owned_deployment:
                try:
                    undeploy(config.name, cwd, docker, expected_deployment=expected_deployment)
                    record("cleanup", "completed")
                except BaseException as exc:
                    record("cleanup", "failed", error_type=type(exc).__name__)
                    raise
            record("finish", payload["status"])
        finally:
            release_run_directories(cwd, reserved_runs)
    return ExperimentResult(archive, payload["status"], owned, suite_dir, tuple(suite_dirs))
