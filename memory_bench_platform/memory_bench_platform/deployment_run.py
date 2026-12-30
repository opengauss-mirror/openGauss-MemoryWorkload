"""Bind deployed physical services to ordinary native workflow runs."""
from __future__ import annotations

import json
import hashlib
import os
import signal
import subprocess
import sys
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .deployment_config import load_deployment, resolve_groups
from .deployment_docker import DockerClient
from . import deployment_lifecycle
from .deployment_lifecycle import status
from .deployment_store import DeploymentStore, deployment_identity
from .deployment_context import (CONTEXT, build_deployment_context, prepare_run_state,
                                 probe_run_state, record_execution_evidence, write_declared_policy,
                                 resolve_model_mode)
from .flywheel.schema import write_document


def _child_url(group_ports: dict[str, dict[str, int]], service_name: str, template) -> str:
    port = group_ports[service_name][f"{template.container_port}/tcp"]
    return f"{template.endpoint_scheme}://127.0.0.1:{port}"


def _invoke_native(argv: list[str], *, env: dict[str, str], cwd: Path) -> int:
    result = subprocess.run([sys.executable, "-m", "memory_bench_platform.cli", *argv],
                            env=env, cwd=cwd, check=False)
    if result.returncode:
        return result.returncode
    # The native CLI archives failed/invalid evaluations without always exiting
    # nonzero. An incorrect answer (partial) is still a valid benchmark run;
    # missing evidence, failed setup or an unavailable judge is not.
    try:
        run_id = argv[argv.index("--run-id") + 1]
        summary = json.loads((cwd / "runs" / run_id / "reports" / "summary.json").read_text())
        valid = (summary.get("status") in {"passed", "partial"}
                 and summary.get("run_validity", {}).get("valid", True) is True)
    except (OSError, ValueError, IndexError, AttributeError):
        valid = False
    if not valid:
        print("Native run has a missing, failed or invalid summary; see its run archive.", file=sys.stderr)
        return 1
    return 0



def _configure_memory_usage(env, memory, state, group, directory):
    """Bind accounting to a new, exclusively owned memory instance."""
    if env.get("MEMORY_BENCH_TOKEN_USAGE", "1").lower() in {"0", "false", "off"}:
        return
    if "MEMORY_BENCH_MEMORY_TOKEN_SOURCE" in env:
        return
    if memory.model_proxy:
        from .deployment_compose import TOKEN_PROXY_SERVICE
        audit_dir = directory / group.project_key / "state" / TOKEN_PROXY_SERVICE / "0" / "audit"
        env.update(MEMORY_BENCH_MEMORY_TOKEN_SOURCE="model_proxy",
                   MEMORY_BENCH_TOKEN_PROXY_EXCLUSIVE="1",
                   MEMORY_BENCH_TOKEN_PROXY_AUDIT_DIR=str(audit_dir))
        return audit_dir
    for index, mount in enumerate(memory.state_mounts):
        if mount.token_proxy_audit:
            audit_dir = directory / group.project_key / "state" / "memory" / str(index) / "audit"
            env.update(MEMORY_BENCH_MEMORY_TOKEN_SOURCE="model_proxy",
                       MEMORY_BENCH_TOKEN_PROXY_EXCLUSIVE="1",
                       MEMORY_BENCH_TOKEN_PROXY_AUDIT_DIR=str(audit_dir))
            return audit_dir
    if memory.skill == "ogmemory" and env.get("OGMEM_API_URL"):
        env.setdefault("MEMORY_BENCH_OGMEMORY_EXCLUSIVE", "1")
        env.setdefault("MEMORY_BENCH_OGMEMORY_CONTAINER", state.containers[group.project_key]["memory"])

def planned_attempt(run_id: str, combination: str, round_number: int) -> dict:
    return dict(run_id=run_id, combination=combination, round=round_number,
                status="planned", failure_kind=None, reason=None,
                started_at=None, ended_at=None,
                preparation=dict(state_verified=None, state_digest=None))


def reserve_run_directories(cwd: Path, attempts: list[dict]) -> dict:
    reserved = {}
    try:
        if len({a["run_id"] for a in attempts}) != len(attempts):
            raise ValueError("invalid_attempt_plan")
        from .flywheel.schema import validate_definition
        for attempt in attempts:
            validate_definition(attempt, "deployment-context.schema.json", "attempt")
        for attempt in attempts:
            path = cwd / "runs" / attempt["run_id"]
            path.mkdir(parents=True, exist_ok=False)
            info = path.stat()
            reserved[attempt["run_id"]] = (info.st_dev, info.st_ino)
    except BaseException:
        release_run_directories(cwd, reserved)
        raise
    return reserved


def release_run_directories(cwd: Path, reserved: dict) -> None:
    for run_id, identity in reserved.items():
        path = cwd / "runs" / run_id
        try:
            info = path.lstat()
            if (info.st_dev, info.st_ino) == identity and not path.is_symlink():
                path.rmdir()  # Only this call's still-empty reservations are removed.
        except OSError:
            pass


def _repeat_proxy_window(audit_dir: Path, run_id: str, experiment_dir: Path) -> Path:
    """Keep one experiment claim and distinct run claims, under the deployment lock."""
    audit_dir = audit_dir.resolve()
    owner = {"experiment_dir": str(experiment_dir.resolve())}
    claim = audit_dir / "run-owner.json"
    try:
        with claim.open("x", encoding="utf-8") as stream:
            json.dump(owner, stream)
    except FileExistsError:
        if json.loads(claim.read_text(encoding="utf-8")) != owner:
            raise ValueError("memory-system proxy belongs to another experiment or run")
    window = audit_dir / "windows" / run_id
    window.mkdir(parents=True)
    for name in ("manifest.json", "requests.jsonl"):
        (window / name).symlink_to(audit_dir / name)
    return window


def run_deployment(name: str, cwd: Path, combination_id: str | None, docker: DockerClient,
                   invoke: Callable[..., int] = _invoke_native,
                   profiling_config: Path | None = None, *,
                   owned_experiment: bool = False,
                   usage_scope: Path | None = None,
                   attempts: list[dict] | None = None,
                   comparison_policies: dict | None = None,
                   on_attempt: Callable[[], None] | None = None,
                   expected_deployment: dict | None = None, reserved_runs: dict | None = None) -> int:
    store = DeploymentStore(cwd)
    store.acquire_lock(name)
    owned_reservations = {}
    try:
        if expected_deployment is not None and deployment_identity(store.read(name)) != expected_deployment:
            raise ValueError("experiment_deployment_changed")
        checked = status(name, cwd, docker)
        if not checked.ready:
            raise ValueError("deployment is not ready: " + "; ".join(checked.drift))
        state = checked.state
        config = load_deployment(Path(state.config_path))
        if deployment_lifecycle.disposable_ogmemory(config) and not (owned_experiment and expected_deployment):
            raise ValueError("disposable instance requires an owned experiment")
        groups = {combo.id: group for group in resolve_groups(config) for combo in group.combinations}
        if combination_id and combination_id not in groups:
            raise ValueError(f"unknown combination: {combination_id}")
        combos = [combo for combo in config.combinations if not combination_id or combo.id == combination_id]
        suite_id = f"{name}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
        suite_dir = cwd / "runs" / suite_id
        suite_dir.mkdir(parents=True)
        from .flywheel.schema import validate_definition
        if attempts is None:
            attempts = [planned_attempt(f"{suite_id}-{c.id}", c.id, 1) for c in combos]
        if len(attempts) != len(combos) or {a["combination"] for a in attempts} != {c.id for c in combos}:
            raise ValueError("invalid_attempt_plan")
        for attempt in attempts:
            validate_definition(attempt, "deployment-context.schema.json", "attempt")
            if attempt["status"] != "planned":
                raise ValueError("attempt_already_started")
        if len({a["run_id"] for a in attempts}) != len(attempts) or len({a["round"] for a in attempts}) != 1:
            raise ValueError("invalid_attempt_plan")
        policies = (comparison_policies if comparison_policies is not None else
                    {c.id: config.experiment.comparison_policy for c in combos})
        if policies.keys() != {c.id for c in combos}:
            raise ValueError("invalid_comparison_policies")
        from .flywheel.schema import sha256_json
        for policy in policies.values():
            if policy is not None:
                validate_definition(policy, "compare-result.schema.json", "policy")
        common = next(iter(policies.values()))
        if not all(value == common for value in policies.values()):
            common = None
        if reserved_runs is None:
            owned_reservations = reserve_run_directories(cwd, attempts)
            reserved_runs = owned_reservations
        for attempt in attempts:
            path = cwd / "runs" / attempt["run_id"]
            info = path.lstat()
            if (path.is_symlink() or (info.st_dev, info.st_ino) != reserved_runs.get(attempt["run_id"])
                    or not path.is_dir() or any(path.iterdir())):
                raise ValueError("run_reservation_changed")
        records = {a["combination"]: dict(combination=a["combination"],
                   memory_instance=groups[a["combination"]].memory_instance_id,
                   run_id=a["run_id"], status="pending") for a in attempts}
        summary = {"schema": "deployment-suite/2", "deployment": name, "suite_id": suite_id,
                   "combinations": list(records.values()), "attempts": attempts,
                   "comparison_policies": policies, "comparison_policy": common,
                   "policy_sha256": sha256_json(common) if common else None,
                   "policy_sha256_by_combination": {k: sha256_json(v) if v else None for k, v in policies.items()}}

        def persist():
            temporary = suite_dir / ".suite_summary.json.tmp"
            temporary.write_text(json.dumps(summary, indent=2), encoding="utf-8")
            os.replace(temporary, suite_dir / "suite_summary.json")
            if on_attempt is not None:
                on_attempt()

        persist()
        all_endpoint_names = {service.client.endpoint_env for service in [*config.agents.values(), *config.memories.values()]
                              if service.client}
        result_code = 0
        try:
            for combo in combos:
                record = records[combo.id]
                attempt = next(a for a in attempts if a["combination"] == combo.id)
                attempt.update(status="running", started_at=datetime.now(timezone.utc).isoformat())
                record["status"] = "running"
                persist()
                run_dir = cwd / "runs" / record["run_id"]
                evidence = dict(state_verified=False, state_digest=None, post_state_digest=None,
                                failure_kind=None, reason=None)
                record["experiment_evidence"] = evidence
                stage = "setup"
                try:
                    group = groups[combo.id]
                    agent = config.agents[combo.agent]
                    memory = group.memory_template
                    group_ports = state.ports[group.project_key]
                    env = os.environ.copy()
                    for endpoint in all_endpoint_names:
                        env.pop(endpoint, None)
                    for key in ("OPENCLAW_POOL_ENABLED", "OPENCLAW_POOL_ROUTE_PREFIX"):
                        env.pop(key, None)
                    for template in (agent, memory):
                        if not template.client:
                            continue
                        for target, source in template.client.environment_from.items():
                            env[target] = os.environ[source]
                    memory_service = "agent_" + combo.id.replace("-", "_") if memory.placement == "agent" else "memory"
                    if memory.container_port:
                        env[memory.client.endpoint_env] = _child_url(group_ports, memory_service, memory)
                    if combo.gateway_pool:
                        pool = group.gateway_pools[combo.id]
                        pool_name = "gateway_pool_" + combo.id.replace("-", "_")
                        env[agent.client.endpoint_env] = _child_url(group_ports, pool_name, pool)
                        env["OPENCLAW_TRANSPORT"] = "http"
                        env["OPENCLAW_POOL_ENABLED"] = "1"
                        env["OPENCLAW_POOL_ROUTE_PREFIX"] = f"{suite_id}:{combo.id}"
                    elif agent.client:
                        env[agent.client.endpoint_env] = _child_url(group_ports, "agent_" + combo.id.replace("-", "_"), agent)
                    env.pop("MEMORY_BENCH_DEPLOYED_SAMPLE_GATEWAYS", None)
                    if agent.skill == "openclaw":
                        # Only a bound plugin Gateway can supply a local session directory.
                        env["OPENCLAW_STATE_DIR"] = ""
                        env.pop("OPENCLAW_SESSION_JSONL", None)
                    binding = state.plugin_runtimes.get(combo.id)
                    bindings = [binding] if binding else []
                    for service_name in combo.agent_services()[1:] if binding else ():
                        bindings.append(state.plugin_runtimes[service_name])
                    if binding:
                        from .deployment_plugins import plugin_environment
                        gateways = [plugin_environment(item, state, _child_url(group_ports, item["service"], agent),
                                                       _child_url(group_ports, item["service"], memory)
                                                       if memory.placement == "agent" and memory.container_port
                                                       else env.get(memory.client.endpoint_env, "")) for item in bindings]
                        if len(gateways) > 1:
                            if memory.skill == "openviking":
                                for gateway in gateways:
                                    gateway["OPENVIKING_MANAGED_SAMPLE_USER"] = "1"
                            env.update({k: v for k, v in gateways[0].items() if k in ("OGMEM_API_URL", "OGMEM_API_KEY")})
                            if memory.skill == "ogmemory" and env.get("MEMORY_BENCH_OGMEMORY_EXCLUSIVE") == "1":
                                env["MEMORY_BENCH_OGMEMORY_CONTAINER"] = state.containers[group.project_key]["memory"]
                            env["MEMORY_BENCH_DEPLOYED_SAMPLE_GATEWAYS"] = json.dumps(gateways)
                        else:
                            env.update(gateways[0])
                    if owned_experiment and len(group.combinations) == 1:
                        audit_dir = _configure_memory_usage(env, memory, state, group, store.directory(name))
                        if audit_dir is not None and usage_scope is not None:
                            from . import token_usage as tokens
                            with tokens.scope(dict(run_id=record["run_id"], run_dir=run_dir,
                                    memory_backend=memory.skill, memory_integration=combo.memory_integration,
                                    memory_token_source="model_proxy")):
                                window = tokens.best_effort(_repeat_proxy_window, audit_dir,
                                                           record["run_id"], usage_scope)
                            if window is None:
                                env["MEMORY_BENCH_TOKEN_PROXY_EXCLUSIVE"] = "0"
                            else:
                                env["MEMORY_BENCH_TOKEN_PROXY_AUDIT_DIR"] = str(window)
                    argv = ["run", "--benchmark", combo.benchmark, "--agent", agent.skill,
                            "--memory-backend", memory.skill, "--memory-integration", combo.memory_integration,
                            "--data-path", str((group.source_root / combo.data_path).resolve()),
                            "--run-id", records[combo.id]["run_id"]]
                    if config.hardware_profile:
                        argv += ["--hardware-profile", config.hardware_profile]
                    sample_limit = (combo.execution.sample_concurrency if combo.memory_integration == "backend_direct"
                                    else max(1, len(bindings)))
                    if sample_limit > 1:
                        if profiling_config:
                            raise ValueError("Phase profiling requires sample_concurrency=1")
                        argv += ["--sample-concurrency", str(sample_limit)]
                    if combo.entrypoint:
                        argv += ["--entrypoint", combo.entrypoint]
                    if combo.execution.qa_concurrency is not None:
                        qa_limit = combo.execution.qa_concurrency
                        if combo.memory_integration == "agent_plugin" and combo.execution.sample_concurrency > 1:
                            qa_limit = min(qa_limit, len(bindings))
                        argv += ["--qa-concurrency", str(qa_limit)]
                    if combo.execution.judge_concurrency is not None:
                        argv += ["--judge-concurrency", str(combo.execution.judge_concurrency)]
                    if profiling_config is not None:
                        from .profiling_config import load_profiling_config
                        from .profiling_targets import resolve_targets
                        profile = load_profiling_config(profiling_config)
                        scoped = state.model_copy(update={"containers": {group.project_key: state.containers[group.project_key]}})
                        targets = resolve_targets(profile, scoped, [], docker=docker)
                        env["MEMORY_BENCH_PROFILE_TARGETS"] = json.dumps([asdict(target) for target in targets])
                        argv += ["--profiling-config", str(profiling_config)]
                    execution = dict(sample_concurrency=sample_limit,
                                     qa_concurrency=int(argv[argv.index("--qa-concurrency") + 1])
                                     if "--qa-concurrency" in argv else None,
                                     judge_concurrency=combo.execution.judge_concurrency)
                    policy = (comparison_policies[combo.id] if comparison_policies is not None
                              else config.experiment.comparison_policy)
                    tei_runtime = {}
                    context = build_deployment_context(state, config, group, combo, execution=execution,
                        model_mode=resolve_model_mode(group, combo, config.experiment.model_mode), declared_policy=policy,
                        docker=docker, child_env=env, tei_runtime=tei_runtime)
                    if tei_runtime:
                        record["tei_runtime"] = tei_runtime
                    if config.experiment.model_controls:
                        from .model_identity import controls_status
                        allow = bool(policy and policy.get("allow_unrevisioned_models"))
                        if controls_status(context["protocol"]["models"], None,
                                           allow_unrevisioned=allow) != "verified":
                            raise ValueError("post_deploy: model_unverified")
                        if not all(context["hardware"]["facts"].values()):
                            raise ValueError("post_deploy: hardware_unverified")
                    context["preparation_result"]["round"] = attempt["round"]
                    write_document(run_dir / CONTEXT, context, "deployment-context.schema.json")
                    if policy is not None:
                        write_declared_policy(run_dir, policy)
                    stage = "preparation"
                    prepared = prepare_run_state(group, combo, state_policy=config.experiment.state_policy,
                                                 docker=docker, containers=state.containers[group.project_key])
                    prepared["round"] = attempt["round"]
                    evidence.update(state_digest=prepared["state_digest"])
                    warmup = combo.preparation.warmup
                    if warmup.enabled:
                        results = {}
                        for service_name in deployment_lifecycle._target_services(group, warmup.target, combo):
                            target_id = state.containers[group.project_key].get(service_name)
                            if not target_id:
                                raise ValueError(f"unknown warmup target: {service_name}")
                            docker.exec_json(target_id, warmup.command, timeout_seconds=warmup.timeout_seconds)
                            results[service_name] = {"completed": True}
                        record["warmup"] = results
                    if config.experiment.state_policy != "carry_over":
                        initial = probe_run_state(group, combo, docker=docker,
                                                  containers=state.containers[group.project_key])
                        if initial["state_digest"] != prepared["state_digest"]:
                            raise ValueError("pre_run_state_changed")
                        prepared.update(initial)
                    context["preparation_result"] = prepared
                    context["protocol"]["state"]["expected_digest"] = prepared["state_digest"]
                    write_document(run_dir / CONTEXT, context, "deployment-context.schema.json")
                    attempt["preparation"] = {k: prepared[k] for k in ("state_verified", "state_digest")}
                    persist()
                    stage = "execution"
                    interrupted, rc = False, None
                    try:
                        try:
                            rc = invoke(argv, env=env, cwd=cwd)
                        except KeyboardInterrupt:
                            interrupted = True
                        except OSError:
                            evidence.update(failure_kind="harness_failure", reason="native_launch_failed")
                            raise
                    finally:
                        try:
                            for binding in bindings:
                                from .deployment_plugins import runtime_issues
                                issues = runtime_issues(binding)
                                cid = state.containers[binding["group"]][binding["service"]]
                                inspect = docker.inspect(cid)
                                deadline = time.monotonic() + max(60, (agent.healthcheck_interval_seconds or 0) + 30)
                                while (inspect.get("State", {}).get("Running") and
                                       inspect.get("State", {}).get("Health", {}).get("Status") == "starting" and
                                       time.monotonic() < deadline):
                                    time.sleep(1)
                                    inspect = docker.inspect(cid)
                                if inspect.get("State", {}).get("Health", {}).get("Status") != "healthy":
                                    issues.append("plugin Agent is not healthy after phase restoration")
                                if inspect.get("Id") != cid or not inspect.get("State", {}).get("Running"):
                                    issues.append("plugin Agent container stopped or replaced")
                                if issues:
                                    evidence.update(failure_kind="system_failure", reason="service_state_changed")
                                    raise ValueError("plugin runtime not restored: " + "; ".join(issues))
                                # Native lifecycle phase switches may restart this owned Agent.
                                # Accept only a surviving container with a clean, unchanged runtime.
                                state.restart_counts[cid] = int(inspect.get("RestartCount", 0))
                                state.start_times[cid] = inspect.get("State", {}).get("StartedAt", "")
                                store.write_atomic(state)
                            if "BENCH_TEI_CONTAINER" in memory.environment:
                                try:
                                    actual = docker.tei_identity(memory.environment["BENCH_TEI_CONTAINER"],
                                                                 os.environ["EMBEDDING_BASE_URL"], require_limits=False)
                                except ValueError as exc:
                                    reason = str(exc)
                                    if reason not in {"unverified_embedding_weights", "unverified_embedding_prompt",
                                                      "unverified_embedding_endpoint"}:
                                        raise
                                    tei_runtime["after"] = {"error": reason}
                                    if evidence["failure_kind"] is None:
                                        evidence.update(failure_kind="system_failure", reason=reason)
                                    raise
                                tei_runtime["after"] = actual
                                if actual != tei_runtime.get("before"):
                                    evidence.update(failure_kind="system_failure", reason="embedding_runtime_changed")
                                    raise ValueError("embedding_runtime_changed")
                            if config.experiment.state_policy != "carry_over":
                                post = probe_run_state(group, combo, docker=docker,
                                                       containers=state.containers[group.project_key])
                                evidence["post_state_digest"] = post["state_digest"]
                                if (config.experiment.state_policy == "read_only_seeded"
                                        and post["state_digest"] != prepared["state_digest"]):
                                    raise ValueError("read_only_state_changed")
                        except Exception as exc:
                            if not interrupted and rc not in (130, -signal.SIGINT):
                                raise
                            evidence["state_verified"] = False
                            if evidence["failure_kind"] is None:
                                reason = str(exc)
                                kind = "system_failure" if reason in {"state_preparation_failed", "pre_run_state_changed", "read_only_state_changed"} else "unknown_failure"
                                evidence.update(failure_kind=kind,
                                                reason=reason if kind == "system_failure" else "interrupted_cleanup_failed")
                    if interrupted or rc in (130, -signal.SIGINT):
                        record["return_code"] = rc if rc is not None else 130
                        raise KeyboardInterrupt
                    if combo.gateway_pool:
                        names = [f"agent_{combo.id.replace('-', '_')}_{n}"
                                 for n in range(1, combo.agent_replicas + 1)]
                        names.append(pool_name)
                        for service_name in names:
                            cid = state.containers[group.project_key][service_name]
                            inspect = docker.inspect(cid)
                            if (inspect.get("Id") != cid or
                                int(inspect.get("RestartCount", 0)) != state.restart_counts[cid] or
                                inspect.get("State", {}).get("StartedAt", "") != state.start_times[cid]):
                                evidence.update(failure_kind="system_failure", reason="service_state_changed")
                                raise ValueError(f"pooled service changed during run: {service_name}")
                        snapshot = deployment_lifecycle._pool_status(env[agent.client.endpoint_env])
                        expected_upstreams = {f"http://{name}:{agent.container_port}" for name in names[:-1]}
                        upstreams = snapshot.get("upstreams")
                        if not isinstance(upstreams, list) or len(upstreams) != len(expected_upstreams) or set(upstreams) != expected_upstreams:
                            evidence.update(failure_kind="system_failure", reason="service_state_changed")
                            raise ValueError("gateway pool upstreams changed during run")
                        salt = os.urandom(16)
                        record["gateway_pool"] = {
                            "assigned_users": {hashlib.sha256(salt + user.encode()).hexdigest()[:16]: upstream
                                               for user, upstream in snapshot.get("assignments", {}).items()},
                            "request_counts": snapshot.get("request_counts", {}),
                        }
                    record["status"] = "passed" if rc == 0 else "failed"
                    record["return_code"] = rc
                    evidence["state_verified"] = config.experiment.state_policy != "carry_over" and rc == 0
                    if rc:
                        evidence.update(failure_kind="unknown_failure", reason="native_run_failed")
                    if rc:
                        result_code = 1
                except KeyboardInterrupt:
                    record["status"] = "interrupted"
                    result_code = 130
                    evidence["state_verified"] = False
                    if evidence["failure_kind"] is None:
                        evidence.update(failure_kind="unknown_failure", reason="interrupted")
                    break
                except Exception as exc:
                    record["status"] = "failed"
                    record["error_type"] = type(exc).__name__
                    reason = str(exc) if str(exc) in {"state_preparation_failed", "pre_run_state_changed", "read_only_state_changed"} else "deployment_run_failed"
                    if reason != "deployment_run_failed":
                        evidence.update(state_verified=False, failure_kind="system_failure", reason=reason)
                    else:
                        evidence.update(state_verified=False, failure_kind=evidence["failure_kind"] or
                                        ("harness_failure" if stage == "setup" else "unknown_failure"),
                                        reason=evidence["reason"] or ("deployment_setup_failed" if stage == "setup" else reason))
                    result_code = 1
                    if stage == "setup" or evidence["reason"] == "native_launch_failed":
                        raise
                finally:
                    try:
                        record_execution_evidence(run_dir, evidence=evidence)
                        if record["status"] == "passed" and not all((run_dir / name).is_file() for name in
                                ("run.json", "reports/summary.json", "reports/case_results.json")):
                            raise FileNotFoundError("completed combination has no run archive")
                        if (run_dir / "reports" / "summary.json").exists():
                            from .result_analysis import analyze_run
                            analyze_run(run_dir)
                    except Exception as exc:
                        record["analysis_error_type"] = type(exc).__name__
                        if evidence["failure_kind"] in ("system_failure", "unknown_failure"):
                            evidence["state_verified"] = False
                        else:
                            evidence.update(state_verified=False, failure_kind="harness_failure", reason="archive_analysis_failed")
                        if record["status"] != "interrupted":
                            record["status"] = "failed"
                            result_code = 1
                        record["error_type"] = type(exc).__name__
                        try:
                            record_execution_evidence(run_dir, evidence=evidence)
                        except Exception:
                            pass  # The suite still preserves this archive failure.
                    attempt.update(status=("cancelled" if record["status"] == "interrupted" else
                                           "completed" if record["status"] == "passed" and evidence["failure_kind"] is None else "failed"),
                                   failure_kind=evidence["failure_kind"], reason=evidence["reason"],
                                   ended_at=datetime.now(timezone.utc).isoformat(),
                                   preparation={k: evidence[k] for k in ("state_verified", "state_digest")})
                    record.update({k: attempt[k] for k in ("round", "failure_kind", "reason", "started_at", "ended_at", "preparation")})
                    persist()
        finally:
            persist()
        return result_code
    finally:
        release_run_directories(cwd, owned_reservations)
        store.release_lock(name)
