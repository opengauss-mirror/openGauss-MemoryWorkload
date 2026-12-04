"""Owned deployment → run → offline analysis orchestration."""
from __future__ import annotations

import json
import hashlib
import os
import platform
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .deployment_config import load_deployment
from .deployment_lifecycle import deploy, status, undeploy
from .deployment_run import run_deployment
from .deployment_store import DeploymentStore
from .profiling_config import load_profiling_config
from .result_analysis import analyze_run


@dataclass(frozen=True)
class ExperimentResult:
    archive_dir: Path
    status: str
    owned_deployment: bool
    suite_dir: Path | None


def run_experiment(config_path: Path, profiling_path: Path | None, cwd: Path, docker, *,
                   pressure_test: str | None = None,
                   cleanup_owned_deployment: bool = False) -> ExperimentResult:
    if pressure_test is not None:
        raise ValueError("--pressure-test requires the separate multi-agent pressure implementation")
    config_path = config_path.resolve()
    profiling_path = profiling_path.resolve() if profiling_path else None
    config = load_deployment(config_path)
    cleanup_owned_deployment = cleanup_owned_deployment or config.experiment.cleanup_owned_deployment
    profile = load_profiling_config(profiling_path) if profiling_path else None
    if profile and profile.mode == "required" and profile.hardware.stat != "off" and (
            platform.system() != "Linux" or shutil.which("perf") is None):
        raise RuntimeError("required perf is unavailable on this host")

    archive = cwd / "runs" / "experiments" / f"{config.name}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
    archive.mkdir(parents=True, mode=0o700)
    archive.chmod(0o700)
    payload = {"schema": "profiling-experiment/1", "deployment": config.name,
               "status": "running", "owned_deployment": False,
               "suite_dir": None, "steps": []}

    def record(step: str, state: str, **details) -> None:
        payload["steps"].append({"step": step, "state": state, **details})
        if state == "failed":
            payload["status"] = "failed"
        temporary = archive / ".experiment.json.tmp"
        temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(temporary, archive / "experiment.json")

    owned = False
    suite_dir = None
    try:
        record("create", "completed")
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
            deploy(config_path, cwd, docker)
            owned = True
            payload["owned_deployment"] = True
            record("deploy", "completed")
        checked = status(config.name, cwd, docker)
        if not checked.ready:
            raise RuntimeError("deployment is not ready: " + "; ".join(checked.drift))
        record("verify", "completed")
        before = set((cwd / "runs").glob(f"{config.name}-*/suite_summary.json"))
        accounting = {"owned_experiment": True} if owned and cleanup_owned_deployment else {}
        rc = run_deployment(config.name, cwd, None, docker, profiling_config=profiling_path, **accounting)
        summaries = set((cwd / "runs").glob(f"{config.name}-*/suite_summary.json")) - before
        if len(summaries) != 1:
            raise RuntimeError("suite summary is missing or ambiguous")
        summary_path = summaries.pop()
        suite_dir = summary_path.parent
        payload["suite_dir"] = str(suite_dir)
        record("run", "completed" if rc == 0 else "failed", return_code=rc)
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        combinations = summary.get("combinations", [])
        if not combinations:
            raise RuntimeError("suite has no combinations")
        for combination in combinations:
            child = cwd / "runs" / combination["run_id"]
            if all((child / name).is_file() for name in
                   ("run.json", "reports/summary.json", "reports/case_results.json")):
                analyze_run(child)
                record("analyze", "completed", run_id=combination["run_id"])
            elif combination.get("status") == "passed":
                raise RuntimeError("completed combination has no run archive")
            else:
                record("analyze", "unavailable", run_id=combination["run_id"], reason="incomplete_run_archive")
        payload["status"] = ("completed" if rc == 0 and all(
            item.get("status") == "passed" for item in combinations) else "failed")
    except BaseException as exc:
        record("experiment", "failed", error_type=type(exc).__name__)
        raise
    finally:
        # Preserve container evidence before removing owned services. Archives are
        # private; raw service logs may contain model inputs or credentials.
        if owned and hasattr(docker, "container_logs"):
            try:
                deployed = DeploymentStore(cwd).read(config.name)
                for group, services in deployed.containers.items():
                    for service, cid in services.items():
                        log = archive / f"{group}-{service}.log"
                        with os.fdopen(os.open(log, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "w") as stream:
                            stream.write(docker.container_logs(cid))
                record("logs", "completed")
            except Exception as exc:
                record("logs", "unavailable", error_type=type(exc).__name__)
        if owned and cleanup_owned_deployment:
            try:
                undeploy(config.name, cwd, docker)
                record("cleanup", "completed")
            except BaseException as exc:
                record("cleanup", "failed", error_type=type(exc).__name__)
                raise
        record("finish", payload["status"])
    return ExperimentResult(archive, payload["status"], owned, suite_dir)
