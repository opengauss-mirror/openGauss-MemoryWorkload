from __future__ import annotations

from . import token_usage

import argparse
import json
from dataclasses import asdict
from datetime import datetime, timezone
import os
from pathlib import Path
import traceback

from .backends import validate_openviking_source
from .external_report_import import import_external_result
from .integration import (
    MANAGED_GATEWAYS,
    adapter_environment,
    sample_runtime_environment,
    build_benchmark_scenario,
    build_run_contract,
    build_cases_from_source,
    execute_external_runner,
    execute_smoke_skill,
    run_memory_plugin_task,
    resolve_run_skill_bundle,
    resolve_benchmark_entrypoint,
    score_benchmark_run,
    validate_agent,
    validate_benchmark,
    validate_smoke,
)
from .evaluation_profiles import resolve_evaluation_governance
from .benchmark_scenario import RunBinding
from .compatibility import resolve_compatibility
from .composer import compose_run_plan
from .answer_prompts import load_answer_prompt, snapshot_prompts, finalize_prompt_models
from .loader import load_agent_skill, load_all_skills, load_benchmark_skill, load_trace_skill
from .paths import SKILLS_ROOT
from .planner import RunPlanRequest, build_run_plan
from .protocol import (
    CaseRecord,
    ExecutionSpec,
    MemoryPluginTaskInput,
    MetricRecord,
    ReportSummary,
    RunRecord,
    StepRecord,
    StepResultRecord,
    TraceEventRecord,
    WorkflowRuntimeContext,
)
from .result_analysis import analyze_run
from .reporter import write_case_results, write_external_result_summary, write_summary
from .resource_monitor import ResourceMonitor
from .storage import RunStorage
from .trace_runtime import TraceRuntime
from .trace_runtime.platform import (
    build_trace_environment,
    build_trace_runtime_config,
    sanitized_trace_config,
    trace_metrics,
    trace_verification,
    validate_trace_protocols,
)
from .versioning import build_external_runner_env, build_version_selection
from .workflow import execute_cases


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _execution_options(args, configured=None) -> ExecutionSpec:
    values = dict(configured or {})
    for name in ("sample_concurrency", "qa_concurrency", "qa_per_sample", "judge_concurrency"):
        value = getattr(args, name, None)
        if value is not None:
            values[name] = value
    spec = ExecutionSpec(**values)
    if (getattr(args, "memory_integration", None) == "agent_plugin"
            and getattr(args, "memory_backend", None) == "ogmemory"
            and (getattr(args, "sample_runtime_config", None) or
                 (spec.sample_concurrency > 1 and not os.environ.get("MEMORY_BENCH_DEPLOYED_SAMPLE_GATEWAYS")))):
        raise ValueError("Use deployment.yaml execution.sample_concurrency for oGMemory plugin sample concurrency; "
                         "--sample-runtime-config is unsupported")
    if spec.qa_per_sample is not None and spec.qa_per_sample > spec.qa_concurrency:
        raise ValueError("--qa-per-sample cannot exceed --qa-concurrency")
    if (getattr(args, "memory_integration", "backend_direct") == "agent_plugin"
            and spec.qa_concurrency > 1
            and ((spec.sample_concurrency == 1 and (spec.qa_per_sample or 1) == 1)
                 or (spec.sample_concurrency > 1 and not (getattr(args, "sample_runtime_config", None)
                                                          or os.environ.get("MEMORY_BENCH_DEPLOYED_SAMPLE_GATEWAYS"))))):
        raise ValueError("agent_plugin requires --qa-concurrency 1 unless parallel samples have dedicated runtime bindings")
    return spec


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="memory-bench")
    sub = parser.add_subparsers(dest="command", required=True)
    token_parser = sub.add_parser("token-summary", help="Rebuild observed Token usage from captured shards (offline)")
    token_parser.add_argument("--run-dir", type=Path, required=True)
    proxy_parser = sub.add_parser("token-proxy", help="Relay dedicated memory-system model traffic and record numeric usage")
    proxy_parser.add_argument("--config", type=Path, required=True)
    proxy_parser.add_argument("--audit-dir", type=Path, required=True)
    proxy_parser.add_argument("--port", type=int, default=0)

    sub.add_parser("list-skills")

    p_deploy = sub.add_parser("deploy")
    p_deploy.add_argument("--config", type=Path)
    p_deploy.add_argument("--agent-config", action="append", default=[])
    p_deploy.add_argument("--memory-config", action="append", default=[])
    deploy_sub = p_deploy.add_subparsers(dest="deploy_action")
    deploy_status = deploy_sub.add_parser("status")
    deploy_status.add_argument("--deployment", required=True)
    p_undeploy = sub.add_parser("undeploy")
    p_undeploy.add_argument("--deployment", required=True)

    p_experiment = sub.add_parser("experiment")
    p_experiment.add_argument("--config", type=Path, required=True)
    p_experiment.add_argument("--profiling-config", type=Path,
                              help="Optional performance collection configuration")
    p_experiment.add_argument("--pressure-test")
    p_experiment.add_argument("--cleanup-owned-deployment", action="store_true")
    p_experiment.add_argument("--repeat", type=_positive_int)
    p_experiment.add_argument("--compare-baseline", action="store_true", default=None)
    p_experiment.add_argument("--confirm-of", type=Path)

    p_plan = sub.add_parser("plan-run")
    p_plan.add_argument("--benchmark", required=True)
    p_plan.add_argument("--agent", required=True)
    p_plan.add_argument("--memory-backend")
    class ExplicitIntegration(argparse.Action):
        def __call__(self, parser, namespace, values, option_string=None):
            setattr(namespace, self.dest, values)
            namespace.memory_integration_explicit = True

    p_plan.add_argument(
        "--memory-integration",
        choices=["backend_direct", "agent_plugin"],
        default="backend_direct",
        action=ExplicitIntegration,
    )
    p_plan.add_argument("--hardware-profile")
    plan_data = p_plan.add_mutually_exclusive_group()
    plan_data.add_argument("--data-path")
    plan_data.add_argument("--workload-config")
    p_plan.add_argument("--run-id")
    p_plan.add_argument("--version-override", action="append", default=[])

    def add_trace_arguments(command_parser: argparse.ArgumentParser) -> None:
        command_parser.add_argument("--trace-mode", choices=["off", "capture", "replay-zero-delay", "replay-with-delay", "mock-fixed"], default="off")
        command_parser.add_argument("--trace-deployment", choices=["managed", "external"], default="managed")
        command_parser.add_argument("--trace-profile", default="openai-compatible@1")
        command_parser.add_argument("--trace-bundle")
        command_parser.add_argument("--trace-output")
        command_parser.add_argument("--trace-copies", type=int, default=1)
        command_parser.add_argument("--trace-delay-scale", type=float, default=1.0)
        command_parser.add_argument("--trace-channel", action="append", default=[])
        command_parser.add_argument("--trace-identity-policy", action="append", default=[], metavar="CHANNEL=POLICY",
                                    help="Strict chat replay only: ogmemory-ids/1 or ogmemory-ids/2")
        command_parser.add_argument("--trace-endpoint", action="append", default=[])
        command_parser.add_argument("--trace-upstream", action="append", default=[])
        command_parser.add_argument(
            "--trace-redact-json-pointer", action="append", default=[]
        )

    add_trace_arguments(p_plan)

    p_run = sub.add_parser("run")
    p_run.add_argument("--config", type=Path, help="experiment/1 configuration for existing services")
    p_run.add_argument("--benchmark")
    p_run.add_argument("--agent")
    p_run.add_argument("--deployment")
    p_run.add_argument("--combination")
    p_run.add_argument("--pressure-test")
    p_run.add_argument("--memory-backend")
    p_run.add_argument(
        "--memory-integration",
        choices=["backend_direct", "agent_plugin"],
        default="backend_direct",
        action=ExplicitIntegration,
    )
    p_run.add_argument("--hardware-profile")
    p_run.add_argument("--profiling-config", type=Path)
    run_data = p_run.add_mutually_exclusive_group()
    run_data.add_argument("--data-path")
    run_data.add_argument("--workload-config")
    p_run.add_argument("--entrypoint")
    p_run.add_argument("--run-id")
    p_run.add_argument("--smoke-gate")
    p_run.add_argument("--version-override", action="append", default=[])
    add_trace_arguments(p_run)
    for command_parser in (p_plan, p_run):
        command_parser.add_argument("--sample-concurrency", type=_positive_int, default=None,
            help="Concurrent independent samples (default: 1)")
        command_parser.add_argument("--sample-runtime-config", type=Path,
            help="Manual sample-to-Gateway bindings for other plugins; use deployment.yaml for oGMemory")
        command_parser.add_argument("--qa-concurrency", type=_positive_int, default=None,
            help="Global concurrent QA cases (default: 1)")
        command_parser.add_argument("--qa-per-sample", type=_positive_int, default=None,
            help="Concurrent questions per sample (defaults to 1 for plugins, global QA limit for direct)")
        command_parser.add_argument("--judge-concurrency", type=_positive_int, default=None,
            help="Concurrent Judges for either integration mode (default: 1)")

    p_validate = sub.add_parser("validate")
    p_validate.add_argument("--benchmark")
    p_validate.add_argument("--agent")
    p_validate.add_argument("--smoke")
    p_validate.add_argument("--memory-backend")
    p_validate.add_argument("--trace")
    p_validate.add_argument("--source-path")
    validate_data = p_validate.add_mutually_exclusive_group()
    validate_data.add_argument("--data-path")
    validate_data.add_argument("--workload-config")
    p_validate.add_argument("--api-base", default="https://ark.cn-beijing.volces.com/api/coding/v3")
    p_validate.add_argument("--api-key", default="")
    p_validate.add_argument("--vlm-model", default="doubao-seed-2.0-pro")
    p_validate.add_argument("--embedding-model", default="doubao-embedding-vision")

    p_compare = sub.add_parser("compare", help="Compare frozen run or experiment archives offline")
    p_compare.add_argument("--baseline", type=Path, action="extend", nargs="+", default=[])
    p_compare.add_argument("--candidate", type=Path, action="extend", nargs="+", required=True)
    p_compare.add_argument("--against-baseline", action="store_true")
    p_compare.add_argument("--baseline-dir", type=Path)
    p_compare.add_argument("--confirm-of", type=Path)
    p_compare.add_argument("--required-metric", action="append", default=[])
    p_compare.add_argument("--primary-metric", action="append", default=[])
    for name in ("quality-margin", "min-coverage", "alpha", "min-effect", "guardrail-margin"):
        p_compare.add_argument("--" + name, type=float, default=None)
    p_compare.add_argument("--fail-on", default="", help="Comma-separated verdicts that return exit code 3")

    p_baseline = sub.add_parser("baseline", help="Manage controlled team baselines")
    baseline_actions = p_baseline.add_subparsers(dest="baseline_action", required=True)
    b_list = baseline_actions.add_parser("list")
    b_show = baseline_actions.add_parser("show")
    b_promote = baseline_actions.add_parser("promote")
    for command in (b_list, b_show, b_promote):
        command.add_argument("--baseline-dir", type=Path)
    show_source = b_show.add_mutually_exclusive_group(required=True)
    show_source.add_argument("--key")
    show_source.add_argument("--run", type=Path)
    promote_source = b_promote.add_mutually_exclusive_group(required=True)
    promote_source.add_argument("--compare", type=Path)
    promote_source.add_argument("--run", type=Path, action="append")
    promote_source.add_argument("--experiment", type=Path)
    b_promote.add_argument("--combination")
    b_promote.add_argument("--force", action="store_true")
    b_promote.add_argument("--reason", required=True)

    p_analyze = sub.add_parser("analyze-run")
    p_analyze.add_argument("--run-dir", required=True)

    p_score = sub.add_parser("score-run")
    p_score.add_argument("--benchmark", required=True)
    p_score.add_argument("--run-dir", required=True)
    p_score.add_argument("--data-path")

    p_run_smoke = sub.add_parser("run-smoke")
    p_run_smoke.add_argument("--smoke", required=True)
    p_run_smoke.add_argument("--run-id")

    return parser


def _plan_from_args(args: argparse.Namespace):
    request = RunPlanRequest(
        benchmark_id=args.benchmark,
        agent_id=args.agent,
        run_id=getattr(args, "run_id", None),
        memory_backend=args.memory_backend,
        memory_integration=args.memory_integration,
        hardware_profile=args.hardware_profile,
        data_path=args.data_path,
    )
    return build_run_plan(request)


def _parse_version_overrides(raw_items: list[str] | None) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for item in raw_items or []:
        if "=" not in item:
            raise SystemExit(f"invalid --version-override value: {item!r}; expected target=version")
        target, version = item.split("=", 1)
        target = target.strip()
        version = version.strip()
        if not target or not version:
            raise SystemExit(f"invalid --version-override value: {item!r}; expected target=version")
        overrides[target] = version
    return overrides


def _validate_installed_trace_protocols(trace_config) -> None:
    loaded = load_all_skills(SKILLS_ROOT)
    supported = {
        protocol
        for manifest in loaded["traces"]
        for protocol in manifest.protocols
    }
    validate_trace_protocols(trace_config, supported)


def _archive_trace_runtime(
    storage: RunStorage,
    run_dir: Path,
    runtime: TraceRuntime,
    run_id: str,
) -> tuple[dict, list[dict]]:
    summary = runtime.verify_and_collect()
    runtime.collect(run_dir, summary)
    summary_payload = summary.model_dump(mode="json")
    verification = trace_verification(summary)
    metrics = trace_metrics(summary, run_id)
    storage.write_json_record(run_dir, "records/trace_runtime_summary.json", summary_payload)
    storage.write_json_record(run_dir, "records/trace_verification.json", verification)
    if runtime.config.mode == "capture" and runtime.config.output_path:
        source = Path(runtime.config.output_path).resolve()
        target = (run_dir / "artifacts" / "provider_traces").resolve()
        if source != target:
            storage.mirror_tree(run_dir, source, "artifacts/provider_traces")
    return verification, metrics


def _write_trace_metrics(storage: RunStorage, run_dir: Path, metrics: list[dict]) -> None:
    records_path = run_dir / "records" / "metrics.json"
    existing = []
    if records_path.exists():
        existing = json.loads(records_path.read_text(encoding="utf-8"))
    storage.write_json_record(run_dir, "records/metrics.json", [*existing, *metrics])


def _stop_and_archive_trace_runtime(
    storage: RunStorage,
    run_dir: Path,
    runtime: TraceRuntime,
    run_id: str,
) -> tuple[dict, list[dict]]:
    runtime.stop()
    verification, metrics = _archive_trace_runtime(storage, run_dir, runtime, run_id)
    _write_trace_metrics(storage, run_dir, metrics)
    return verification, metrics


def _build_version_selection(benchmark_manifest, agent_manifest, *, overrides: dict[str, str]) -> dict[str, dict]:
    return {
        "benchmark": build_version_selection(benchmark_manifest, overrides=overrides),
        "agent": build_version_selection(agent_manifest, overrides=overrides),
    }


def _extract_case_result_rows(cases: list[CaseRecord], judge_results: list, step_results: list) -> list[dict]:
    case_map = {case.case_id: case for case in cases}

    rows: list[dict] = []
    for judge in judge_results:
        case = case_map.get(judge.case_id)
        expected_step_id = str(case.reference.get("expected_step_id", "") or "") if case else ""
        if expected_step_id:
            matched_results = [item for item in step_results if item.step_id == expected_step_id]
        else:
            matched_results = [item for item in step_results if item.step_id.startswith(f"{judge.case_id}-")]
        response = ""
        verification = None
        if matched_results:
            structured = matched_results[-1].structured_output
            extractor = str(case.reference.get("evaluation_extractor") or "qa_answer") if case else "qa_answer"
            if extractor == "evidence_text":
                output = structured.get("output", {}) if isinstance(structured, dict) else {}
                response = str(
                    (output.get("evidence_text") if isinstance(output, dict) else "")
                    or structured.get("evidence_text")
                    or ""
                )
            else:
                response = str(
                    structured.get("agent_answer")
                    or structured.get("text_output")
                    or structured.get("stdout_text")
                    or ""
                )
            raw = structured.get("raw", {}) if isinstance(structured, dict) else {}
            raw_stderr = str(raw.get("stderr", "") or "") if isinstance(raw, dict) else ""
            verification = raw.get("qa_memory_verification") if isinstance(raw, dict) else None
        else:
            raw_stderr = ""
        reference = case.reference if case else {}
        rows.append(
            {
                "case_id": judge.case_id,
                "question": str(reference.get("question", "")),
                "expected_answer": str(reference.get("expected_answer", "")),
                "response": response,
                "category": str(reference.get("category", "") or reference.get("question_type", "")),
                "error_detail": raw_stderr or (matched_results[-1].gate_detail if matched_results else ""),
                **({"qa_memory_verification": verification} if verification else {}),
                "label": judge.label,
                "passed": judge.passed,
                "score": judge.score,
                "rationale": judge.rationale,
                "retry_count": judge.retry_count,
                "attempt_errors": judge.attempt_errors,
            }
        )
    return rows


def _summarize_native_evaluation(
    cases: list[CaseRecord],
    steps: list[StepRecord],
    judge_results: list,
    step_results: list,
) -> dict:
    valid_results = [item for item in judge_results if item.passed is not None]
    passed_cases = sum(1 for item in valid_results if item.passed is True)
    failed_cases = sum(1 for item in valid_results if item.passed is False)
    ungraded_cases = len(judge_results) - len(valid_results)

    result_by_id = {item.step_id: item for item in step_results}
    setup_case_ids = [
        case.case_id
        for case in cases
        if "phase:setup" in case.labels
    ]
    ready_checkpoints = 0
    timed_out_setups: set[str] = set()
    failed_setups: set[str] = set()
    checkpoint_rows: list[dict] = []
    ready_latencies: list[int] = []
    for case_id in setup_case_ids:
        expected = [step for step in steps if step.case_id == case_id]
        ready = all(
            step.step_id in result_by_id and result_by_id[step.step_id].status == "passed"
            for step in expected
        )
        barrier_steps = [
            step
            for step in expected
            if step.operator_kind == "poll"
            or str(step.inputs.get("action") or "")
            in {"flush", "commit", "wait_ready", "status"}
        ]
        latency_ms = sum(
            result_by_id[step.step_id].duration_ms or 0
            for step in barrier_steps
            if step.step_id in result_by_id
        )
        case = next(item for item in cases if item.case_id == case_id)
        if any(dependency in failed_setups for dependency in case.depends_on_cases):
            ready = False
        upstream_timed_out = any(dependency in timed_out_setups for dependency in case.depends_on_cases)
        if upstream_timed_out or (not ready and any(
            step.step_id in result_by_id and
            result_by_id[step.step_id].structured_output.get("raw", {}).get("error", {}).get("code") == "CompactTimeout"
            for step in expected
        )):
            ready = False
            timed_out_setups.add(case_id)
        if not ready:
            failed_setups.add(case_id)
        checkpoint_rows.append(
            {
                "setup_case_id": case_id,
                "checkpoint_id": case.source_metadata.get("checkpoint_id"),
                "ready": ready,
                **({"degraded_reason": "memory_compact_timeout"} if case_id in timed_out_setups else {}),
                "readiness_latency_ms": latency_ms,
                "failed_steps": [
                    step.step_id
                    for step in expected
                    if step.step_id not in result_by_id
                    or result_by_id[step.step_id].status != "passed"
                ],
            }
        )
        if ready:
            ready_checkpoints += 1
            ready_latencies.append(latency_ms)
    executed_runtime = [item for item in step_results if item.status != "skipped"]
    runtime_failures = [item for item in executed_runtime if item.status == "failed"]

    raw_benchmark_score = (
        round(passed_cases / len(valid_results), 4)
        if valid_results
        else None
    )
    checkpoint_ready_rate = (
        round(ready_checkpoints / len(setup_case_ids), 4)
        if setup_case_ids
        else None
    )
    runtime_failure_rate = (
        round(len(runtime_failures) / len(executed_runtime), 4)
        if executed_runtime
        else 0.0
    )
    readiness_latency_ms = (
        round(sum(ready_latencies) / len(ready_latencies), 3)
        if ready_latencies
        else 0.0
    )
    evaluation_coverage = (
        round(len(valid_results) / len(judge_results), 4) if judge_results else 0.0
    )
    qa_cases = {case.case_id for case in cases
                if case.reference.get("evaluation_target") == "qa_answer"}
    setup_affected = {case.case_id for case in cases if case.case_id in qa_cases
                      and any(dependency in failed_setups for dependency in case.depends_on_cases)}
    recall_failed = {item.case_id for item in steps if item.operator_kind == "memory"
                     and item.inputs.get("action") == "recall" and item.case_id in qa_cases
                     and item.step_id in result_by_id and result_by_id[item.step_id].status == "failed"}
    recall_empty = {item.case_id for item in steps if item.operator_kind == "memory"
                    and item.inputs.get("action") == "recall" and item.case_id in qa_cases
                    and item.step_id in result_by_id and result_by_id[item.step_id].status == "passed"
                    and not result_by_id[item.step_id].structured_output.get("output", {}).get("evidence_text")}
    without_memory = {item.case_id for item in steps if item.case_id in qa_cases and item.step_id in result_by_id
                      and result_by_id[item.step_id].structured_output.get("qa_degradation", {}).get("without_memory")}
    degraded_cases = setup_affected | recall_failed | without_memory
    degraded_scores = [item.passed for item in valid_results if item.case_id in degraded_cases]
    def qa_group(ids):
        scores = [item.passed for item in valid_results if item.case_id in ids]
        return {"cases": len(ids), "graded": len(scores), "correct": sum(scores),
                "accuracy": round(sum(scores) / len(scores), 4) if scores else None}
    case_verification = {}
    for step in steps:
        if step.case_id not in qa_cases or step.operator_kind != "agent" or step.step_id not in result_by_id:
            continue
        verification = result_by_id[step.step_id].structured_output.get("raw", {}).get("qa_memory_verification")
        if verification:
            case_verification[step.case_id] = verification["status"]
    verification_summary = {}
    if case_verification:
        verified = {cid for cid, state in case_verification.items() if state == "verified"} - degraded_cases
        verification_summary = {
            "answered": qa_group(qa_cases),
            "verified": qa_group(verified),
            "unverified": qa_group({cid for cid, state in case_verification.items() if state == "unverified"}),
            "violations": qa_group({cid for cid, state in case_verification.items() if state == "violation"}),
            "not_reported": qa_group(qa_cases - case_verification.keys()),
            "verified_coverage": round(len(verified) / len(qa_cases), 4),
        }
    return {
        **({"qa_memory_verification": verification_summary} if verification_summary else {}),
        "case_total": len(judge_results),
        "case_passed": passed_cases,
        "case_failed": failed_cases,
        "case_ungraded": ungraded_cases,
        "judge_retry_count": sum(item.retry_count for item in judge_results),
        "judge_retried_cases": sum(item.retry_count > 0 for item in judge_results),
        "benchmark_score": raw_benchmark_score,
        "raw_benchmark_score": raw_benchmark_score,
        "evaluation_coverage": evaluation_coverage,
        "checkpoint_ready_rate": checkpoint_ready_rate,
        "runtime_failure_rate": runtime_failure_rate,
        "readiness_latency_ms": readiness_latency_ms,
        "checkpoints": checkpoint_rows,
        "qa_paths": {"normal": qa_group(qa_cases - degraded_cases),
                     "degraded": qa_group(degraded_cases),
                     "setup_failed": qa_group(setup_affected),
                     "recall_failed": qa_group(recall_failed),
                     "without_memory": qa_group(without_memory),
                     "recall_empty": qa_group(recall_empty)},
        **({"degraded_qa": {"graded": len(degraded_scores), "correct": sum(degraded_scores),
                            "accuracy": round(sum(degraded_scores) / len(degraded_scores), 4)}}
           if degraded_scores else {}),
    }


def _apply_native_run_validity(
    summary: dict,
    config: dict | None = None,
    additional_reasons: list[str] | None = None,
) -> dict:
    config = config or {}
    minimum_coverage = float(config.get("minimum_coverage", 1.0))
    minimum_checkpoint_ready_rate = float(
        config.get("minimum_checkpoint_ready_rate", 1.0)
    )
    maximum_runtime_failure_rate = float(
        config.get("maximum_runtime_failure_rate", 0.0)
    )
    reasons = []
    if float(summary.get("evaluation_coverage", 0.0)) < minimum_coverage:
        reasons.append("evaluation_coverage_below_minimum")
    checkpoint_rate = summary.get("checkpoint_ready_rate")
    if checkpoint_rate is not None and float(checkpoint_rate) < minimum_checkpoint_ready_rate:
        reasons.append("checkpoint_ready_rate_below_minimum")
    if float(summary.get("runtime_failure_rate", 0.0)) > maximum_runtime_failure_rate:
        reasons.append("runtime_failure_rate_above_maximum")
    if any(row.get("degraded_reason") == "memory_compact_timeout" for row in summary.get("checkpoints", [])):
        reasons.append("memory_compact_timeout")
    verification = summary.get("qa_memory_verification", {})
    if verification.get("unverified", {}).get("cases"):
        reasons.append("qa_memory_recall_unverified")
    if verification.get("violations", {}).get("cases"):
        reasons.append("qa_memory_access_violation")
    if verification.get("not_reported", {}).get("graded"):
        reasons.append("qa_memory_verification_not_reported")
    for reason in additional_reasons or []:
        if reason not in reasons:
            reasons.append(reason)
    validity = {
        "valid": not reasons,
        "reasons": reasons,
        "thresholds": {
            "minimum_coverage": minimum_coverage,
            "minimum_checkpoint_ready_rate": minimum_checkpoint_ready_rate,
            "maximum_runtime_failure_rate": maximum_runtime_failure_rate,
        },
        "observed": {
            "evaluation_coverage": summary.get("evaluation_coverage"),
            "checkpoint_ready_rate": checkpoint_rate,
            "runtime_failure_rate": summary.get("runtime_failure_rate"),
        },
    }
    resolved = dict(summary)
    resolved["run_validity"] = validity
    resolved["benchmark_score"] = (
        resolved.get("raw_benchmark_score") if validity["valid"] else None
    )
    return resolved


def _archive_run_failure(
    *,
    storage: RunStorage,
    run_dir: Path,
    run_record: RunRecord,
    phase: str,
    status: str,
    error: BaseException,
    traceback_text: str,
    details: dict | None = None,
) -> None:
    error_record = {
        "phase": phase,
        "type": type(error).__name__,
        "message": str(error),
        "retryable": False,
        "timestamp": datetime.now().isoformat(),
        "traceback_ref": "logs/run_error.traceback.log",
        "details": details or {},
    }
    storage.write_json_record(run_dir, "records/run_error.json", error_record)
    (run_dir / "logs" / "run_error.traceback.log").write_text(
        traceback_text,
        encoding="utf-8",
    )
    run_record.status = "invalid" if status == "invalid" else "failed"
    run_record.ended_at = datetime.now(timezone.utc)
    storage.write_run_record(run_dir, run_record)
    summary = ReportSummary(
        run_id=run_record.run_id,
        status=run_record.status,
        case_total=0,
        case_passed=0,
        case_failed=0,
        benchmark_score=None,
        raw_benchmark_score=None,
        evaluation_coverage=0.0,
        run_validity={
            "valid": False,
            "reasons": [f"{phase}_failed"],
            "observed": {},
        },
        resource_summary={"run_error": error_record},
        category_summary={},
    )
    write_summary(run_dir, summary.model_dump(mode="json"))
    write_case_results(run_dir, [])


def _sample_finalize_plans(cases, steps):
    owners = {}
    plans = {}
    for case in cases:
        sample = case.source_metadata.get("sample_id") or case.reference.get("sample_id")
        owners[case.case_id] = sample
        counts = plans.setdefault(sample, {"planned_writes": 0, "planned_qa": 0})
        if case.reference.get("evaluation_target") == "qa_answer":
            counts["planned_qa"] += 1
    for step in steps:
        if step.operator_kind == "agent" and step.inputs.get("metadata", {}).get("purpose") == "memory_ingest":
            plans[owners[step.case_id]]["planned_writes"] += 1
    return plans


def _planned_verification_totals(sample_payloads):
    outputs = [payload["output"] for payload in sample_payloads.values()]
    totals = {}
    for section, denominator, counters in (
        ("ingest_verification", "planned", ("verified",)),
        ("recall_verification", "planned_qa", ("verified", "unverified", "checked_qa", "tool_called", "with_evidence")),
    ):
        rows = [output.get(section, {}) for output in outputs]
        if not rows or not all(denominator in row and "verified" in row for row in rows):
            continue
        counts = {key: sum(row[key] for row in rows) for key in (denominator, *counters)
                  if all(key in row for row in rows)}
        planned = counts[denominator]
        counts["coverage"] = counts["verified"] / planned if planned else None
        if "tool_called" in counts:
            counts["tool_call_coverage"] = counts["tool_called"] / planned if planned else None
        totals[section] = counts
    return totals


def _run_plugin_finalize(
    runtime_context: WorkflowRuntimeContext, *, sample_plans=None, finalize_inputs=None, completed_samples=None,
) -> tuple[
    dict | None,
    CaseRecord | None,
    StepRecord | None,
    StepResultRecord | None,
    list[TraceEventRecord],
    MetricRecord | None,
]:
    memory_plugin_id = runtime_context.memory_plugin_id
    if not memory_plugin_id:
        return None, None, None, None, [], None

    case_id = "runtime-lifecycle"
    step_id = "run-memory-plugin-finalize"
    lifecycle_case = CaseRecord(
        case_id=case_id,
        run_id=runtime_context.run_id,
        title="Finalize memory plugin runtime",
        goal="Restore plugin configuration and close the runtime lifecycle.",
        capability="runtime/finalize",
        labels=["phase:lifecycle"],
        judge_mode="none",
    )
    lifecycle_step = StepRecord(
        step_id=step_id,
        case_id=case_id,
        name="memory_plugin_finalize",
        operator_kind="memory_plugin",
        timeout_seconds=90,
        gate_policy="hard",
        inputs={"action": "finalize"},
    )
    started_at = datetime.now()
    traces = [
        TraceEventRecord(
            trace_id=f"{step_id}-started",
            case_id=case_id,
            step_id=step_id,
            event_type="step_started",
            timestamp=started_at,
        )
    ]
    try:
        if runtime_context.sample_environments or completed_samples is not None:
            sample_payloads = dict(completed_samples or {})
            child_context = runtime_context.model_copy(update={"sample_environments": {}})
            for sample in runtime_context.sample_environments:
                with sample_runtime_environment(runtime_context, sample):
                    sample_payloads[sample] = _run_plugin_finalize(
                        child_context, finalize_inputs=sample_plans.get(sample, {"planned_writes": 0, "planned_qa": 0})
                        if sample_plans is not None else None,
                    )[0]
            success = all(p.get("status") == "ok" and p.get("state") == "completed"
                          for p in sample_payloads.values())
            if completed_samples is not None:
                success = success and set(sample_payloads) == set(sample_plans)
            payload = {"protocol_version": "memory-plugin/1",
                       "status": "ok" if success else "failed",
                       "state": "completed" if success else "failed",
                       "output": {"samples": sample_payloads, **(_planned_verification_totals(sample_payloads) if success else {})},
                       "artifacts": [a for p in sample_payloads.values() for a in p.get("artifacts", [])],
                       "error": {} if success else {"message": "One or more sample runtimes failed to finalize"}}
        else:
            payload = run_memory_plugin_task(
                memory_plugin_id,
                MemoryPluginTaskInput(
                    task_id=step_id,
                    action="finalize",
                    inputs=finalize_inputs or {},
                    runtime_context=runtime_context,
                    idempotency_key=f"{runtime_context.run_id}:memory-plugin-finalize",
                ),
            ).model_dump(mode="json")
    except Exception as exc:
        payload = {
            "protocol_version": "memory-plugin/1",
            "status": "failed",
            "state": "failed",
            "operation": {},
            "output": {},
            "metrics": [],
            "artifacts": [],
            "error": {
                "type": type(exc).__name__,
                "code": type(exc).__name__.lower(),
                "category": "runtime",
                "retryable": False,
                "message": str(exc),
            },
        }
    ended_at = datetime.now()
    succeeded = payload.get("status") == "ok" and payload.get("state") == "completed"
    error = payload.get("error", {}) if isinstance(payload.get("error"), dict) else {}
    detail = (
        "memory plugin finalize completed"
        if succeeded
        else str(error.get("message") or "memory plugin finalize failed")
    )
    result = StepResultRecord(
        step_result_id=f"{step_id}-attempt-1",
        step_id=step_id,
        attempt=1,
        status="passed" if succeeded else "failed",
        exit_code=0 if succeeded else 1,
        started_at=started_at,
        ended_at=ended_at,
        duration_ms=int((ended_at - started_at).total_seconds() * 1000),
        stdout_ref="records/memory_plugin_finalize.json",
        structured_output={
            "output": payload.get("output", {}),
            "raw": payload,
        },
        gate_passed=succeeded,
        gate_detail=detail,
    )
    traces.extend(
        [
            TraceEventRecord(
                trace_id=f"{step_id}-finished",
                case_id=case_id,
                step_id=step_id,
                event_type="step_finished",
                timestamp=ended_at,
                payload={"status": result.status},
            ),
            TraceEventRecord(
                trace_id=f"{step_id}-gate",
                case_id=case_id,
                step_id=step_id,
                event_type="gate_passed" if succeeded else "gate_failed",
                timestamp=ended_at,
                payload={"detail": detail},
            ),
        ]
    )
    metric = MetricRecord(
        metric_id=f"{step_id}-duration",
        run_id=runtime_context.run_id,
        case_id=case_id,
        step_id=step_id,
        scope="step",
        name="duration_ms",
        value=result.duration_ms or 0,
        unit="ms",
    )
    return payload, lifecycle_case, lifecycle_step, result, traces, metric


def _prepare_native_cases(
    *,
    args: argparse.Namespace,
    entrypoint,
    run_record: RunRecord,
    run_dir: Path,
    storage: RunStorage,
) -> dict:
    phase = "case_builder"
    failure_details: dict = {}
    try:
        if entrypoint.entrypoint_kind == "scenario_builder":
            phase = "scenario_builder"
            scenario = build_benchmark_scenario(args.benchmark, args.data_path)
            bundle = resolve_run_skill_bundle(
                args.benchmark,
                args.agent,
                args.memory_backend,
                args.memory_integration,
            )
            binding = RunBinding(
                benchmark_id=args.benchmark,
                agent_id=args.agent,
                agent_runtime_id=str(bundle.agent.runtime.get("agent_id") or "").strip()
                or None,
                agent_local=(
                    bool(bundle.agent.runtime.get("local", False))
                    or os.environ.get("MEMORY_BENCH_AGENT_LOCAL", "").strip().lower()
                    in {"1", "true", "yes", "on"}
                ),
                memory_id=bundle.memory_id,
                memory_integration=args.memory_integration,
                memory_plugin_id=bundle.memory_plugin_id,
                run_id=run_record.run_id,
            )
            phase = "compatibility"
            compatibility = resolve_compatibility(
                scenario,
                binding,
                agent=bundle.agent,
                memory=bundle.memory,
                memory_plugin=bundle.memory_plugin,
            )
            phase = "evaluation_governance"
            evaluation_governance = resolve_evaluation_governance(
                bundle.benchmark, scenario
            )
            storage.write_json_record(
                run_dir,
                "records/benchmark_scenario.json",
                scenario.model_dump(mode="json"),
            )
            storage.write_json_record(
                run_dir,
                "records/run_binding.json",
                binding.model_dump(mode="json"),
            )
            storage.write_json_record(
                run_dir,
                "records/compatibility_result.json",
                compatibility.model_dump(mode="json"),
            )
            storage.write_json_record(
                run_dir,
                "records/runtime_capabilities.json",
                compatibility.resolved_capabilities,
            )
            storage.write_json_record(
                run_dir,
                "records/evaluation_profile.json",
                {
                    "governance": evaluation_governance,
                    "default": scenario.evaluation.model_dump(mode="json"),
                    "checkpoints": [
                        {
                            "sample_id": sample.sample_id,
                            "checkpoint_id": event.event_id,
                            "evaluation": event.evaluation.model_dump(mode="json"),
                        }
                        for sample in scenario.samples
                        for event in sample.timeline
                        if event.evaluation is not None
                    ],
                },
            )
            if not compatibility.compatible:
                phase = "compatibility"
                failure_details = compatibility.model_dump(mode="json")
                missing = ", ".join(compatibility.missing_capabilities)
                raise ValueError(
                    f"runtime is incompatible with benchmark scenario: {missing}"
                )
            phase = "answer_prompt"
            skill_dir = SKILLS_ROOT / "benchmarks" / args.benchmark
            answer_prompt = load_answer_prompt(skill_dir, bundle.benchmark)
            phase = "composer"
            cases_payload = compose_run_plan(
                scenario,
                binding,
                compatibility.resolved_capabilities,
                answer_prompt=answer_prompt,
            )
            snapshot_prompts(run_dir, answer_prompt, skill_dir, bundle.benchmark, args.memory_integration)
            storage.write_json_record(
                run_dir,
                "records/composed_run_plan.json",
                cases_payload,
            )
            return cases_payload

        phase = "case_builder"
        return build_cases_from_source(
            args.benchmark,
            args.data_path,
            args.memory_integration,
            run_record.run_id,
        )
    except Exception as exc:
        status = (
            "invalid"
            if phase in {"compatibility", "evaluation_governance"}
            else "failed"
        )
        _archive_run_failure(
            storage=storage,
            run_dir=run_dir,
            run_record=run_record,
            phase=phase,
            status=status,
            error=exc,
            traceback_text=traceback.format_exc(),
            details=failure_details,
        )
        raise


def _write_smoke_result(run_dir: Path, result: dict) -> None:
    reports_dir = run_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "smoke_trace.json").write_text(
        json.dumps(result["probe"], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (reports_dir / "smoke_summary.json").write_text(
        json.dumps(result["validation"], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (reports_dir / "smoke_report.html").write_text(
        str(result["report"].get("html", "")),
        encoding="utf-8",
    )


def _build_smoke_summary(run_id: str, smoke_id: str, result: dict) -> dict:
    validation = result["validation"]
    return {
        "run_id": run_id,
        "status": "passed" if str(validation.get("status", "")).lower() == "passed" else "failed",
        "case_total": len(validation.get("stage_results", [])),
        "case_passed": sum(1 for item in validation.get("stage_results", []) if item.get("passed")),
        "case_failed": sum(1 for item in validation.get("stage_results", []) if not item.get("passed")),
        "category_summary": {},
        "resource_summary": {
            "smoke_id": smoke_id,
            "issues": validation.get("issues", []),
        },
    }


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    from .deployment_env import deployment_environment
    selected_config = getattr(args, "config", None)
    if selected_config is not None and args.command in {"run", "experiment"}:
        from .experiment_config import configured_command, is_experiment
        try:
            unified = is_experiment(selected_config)
            if args.command == "run" or unified:
                # Mixing configuration and selection flags silently changes experiments.
                supplied = vars(args)
                allowed = {"command", "config"}
                defaults = vars(parser.parse_args([args.command, "--config", str(selected_config)]))
                if any(value != defaults.get(key) for key, value in supplied.items() if key not in allowed):
                    raise ValueError("--config cannot be combined with other run/experiment options")
                with configured_command(selected_config, args.command) as configured_argv:
                    return main(configured_argv)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    config_path = None
    if args.command in {"deploy", "experiment"}:
        config_path = getattr(args, "config", None)
    if (args.command == "run" and args.deployment) or (
            args.command == "deploy" and args.deploy_action == "status"):
        from .deployment_store import DeploymentStore
        config_path = Path(DeploymentStore(Path.cwd()).read(args.deployment).config_path)
    try:
        with deployment_environment(config_path):
            return _main(args, parser)
    except ValueError as exc:
        if config_path is None:
            # Preserve the existing non-deployment CLI/API error contract.
            raise
        parser.error(str(exc))


def _main(args, parser) -> None:
    if args.command == "baseline":
        from .flywheel import baseline
        from .flywheel.compare import resolve_inputs
        from .flywheel.schema import canonical_json
        try:
            directory = baseline.resolve_baseline_dir(Path.cwd(), args.baseline_dir)
            if args.baseline_action == "list":
                print(canonical_json(baseline.list_baselines(directory)))
            elif args.baseline_action == "show":
                key = args.key
                if args.run is not None:
                    groups = resolve_inputs([args.run], cwd=Path.cwd())
                    keys = {baseline._lookup_key(group, name) for name, group in groups.items()}
                    if len(keys) != 1:
                        raise ValueError("ambiguous_baseline_key")
                    key = keys.pop()
                document = baseline.load_baseline(directory, key)
                if document is None:
                    raise ValueError("baseline_not_found")
                print(canonical_json(document))
            elif args.compare is not None:
                if args.force:
                    raise ValueError("force_requires_runs")
                print(baseline.promote_compare(args.compare, directory=directory, combination=args.combination, reason=args.reason))
            else:
                if not args.force or args.combination is not None:
                    raise ValueError("force_requires_runs")
                paths = args.run or [args.experiment]
                for path in baseline.force_promote(paths, cwd=Path.cwd(), directory=directory, reason=args.reason):
                    print(path)
        except (ValueError, OSError) as exc:
            parser.error(str(exc) if isinstance(exc, ValueError) else "baseline_operation_failed")
        return

    if args.command == "compare":
        from .flywheel.compare import CompareOptions, run_compare
        try:
            failures = {name.strip() for name in args.fail_on.split(",") if name.strip()}
            if not failures <= {"improved", "regressed", "mixed", "inconclusive", "quality_regression", "incomparable", "invalid"}:
                raise ValueError("invalid_fail_on")
            values = {name: getattr(args, name) for name in ("quality_margin", "min_coverage", "alpha", "min_effect", "guardrail_margin") if getattr(args, name) is not None}
            options = CompareOptions(required_metrics=tuple(args.required_metric), primary_metrics=tuple(args.primary_metric), **values)
            directory = run_compare(args.baseline, args.candidate, cwd=Path.cwd(), options=options,
                                    against_baseline=args.against_baseline, baseline_dir=args.baseline_dir, confirm_of=args.confirm_of)
            verdict = json.loads((directory / "compare.json").read_text(encoding="utf-8"))["total_verdict"]
        except (ValueError, OSError) as exc:
            parser.error(str(exc) if isinstance(exc, ValueError) else "comparison_failed")
        print(str(directory))
        if verdict in failures:
            raise SystemExit(3)
        return

    if args.command == "experiment":
        from .deployment_docker import DockerClient
        from .profiling_experiment import run_experiment
        try:
            result = run_experiment(args.config, args.profiling_config, Path.cwd(), DockerClient(),
                pressure_test=args.pressure_test,
                cleanup_owned_deployment=args.cleanup_owned_deployment,
                repeat=args.repeat, compare_baseline=args.compare_baseline,
                confirm_of=args.confirm_of)
        except ValueError as exc:
            parser.error(str(exc))
        print(str(result.archive_dir))
        if result.status != "completed":
            raise SystemExit(1)
        return
    if args.command in {"deploy", "undeploy"} or (args.command == "run" and args.deployment):
        from .deployment_docker import DockerClient
        from .deployment_lifecycle import deploy, status, undeploy
        from .deployment_run import run_deployment
        docker = DockerClient()
        try:
            if args.command == "deploy" and args.deploy_action == "status":
                checked = status(args.deployment, Path.cwd(), docker)
                print(json.dumps({"ready": checked.ready, "drift": checked.drift,
                                  "deployment": args.deployment}, ensure_ascii=False))
                if not checked.ready:
                    raise SystemExit(1)
            elif args.command == "deploy":
                if not args.config:
                    parser.error("deploy requires --config")
                state = deploy(args.config, Path.cwd(), docker, args.agent_config, args.memory_config)
                print(json.dumps({"deployment": state.name, "ready": state.ready}, ensure_ascii=False))
            elif args.command == "undeploy":
                undeploy(args.deployment, Path.cwd(), docker)
            else:
                if args.pressure_test:
                    parser.error("--pressure-test requires the separate multi-agent pressure implementation")
                if args.combination and not args.deployment:
                    parser.error("--combination requires --deployment")
                conflicts = [name for name in ("benchmark", "agent", "memory_backend", "data_path", "workload_config", "entrypoint", "sample_runtime_config")
                             if getattr(args, name, None)]
                if conflicts or getattr(args, "memory_integration_explicit", False):
                    parser.error("--deployment cannot be combined with manual run selection options")
                if args.sample_concurrency not in (None, 1):
                    parser.error("Configure sample concurrency in deployment.yaml for supported deployment combinations")
                profile_options = ({"profiling_config": args.profiling_config}
                                   if args.profiling_config is not None else {})
                rc = run_deployment(args.deployment, Path.cwd(), args.combination, docker,
                                    **profile_options)
                if rc:
                    raise SystemExit(rc)
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            parser.error(str(exc))
        return
    if args.command == "run" and (not args.benchmark or not args.agent):
        parser.error("run requires --benchmark and --agent unless --deployment is used")
    if args.command == "run" and (args.combination or args.pressure_test):
        parser.error("--combination and --pressure-test require --deployment")
    if args.command == "token-proxy":
        from .token_proxy import serve
        serve(args.config, args.audit_dir, args.port)
        return
    if args.command == "token-summary":
        print(json.dumps(token_usage.rebuild(args.run_dir), ensure_ascii=False, indent=2))
        return
    if args.command in {"run", "plan-run"}:
        try:
            _execution_options(args)
        except ValueError as exc:
            parser.error(str(exc))

    if getattr(args, "workload_config", None):
        from .multi_user_cli import execute
        execute(args, argv)
        return

    if args.command == "list-skills":
        loaded = load_all_skills(SKILLS_ROOT)
        payload = {
            "benchmarks": [skill.id for skill in loaded["benchmarks"]],
            "agents": [skill.id for skill in loaded["agents"]],
            "memories": [skill.id for skill in loaded["memories"]],
            "memory_plugins": [skill.id for skill in loaded["memory_plugins"]],
            "smokes": [skill.id for skill in loaded["smokes"]],
            "traces": [skill.id for skill in loaded["traces"]],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if args.command == "validate":
        payload: dict[str, dict] = {}
        if args.benchmark:
            payload["benchmark"] = validate_benchmark(args.benchmark, args.data_path)
        if args.agent:
            payload["agent"] = validate_agent(args.agent)
        if args.smoke:
            payload["smoke"] = validate_smoke(args.smoke)
        if args.trace:
            trace_manifest = load_trace_skill(SKILLS_ROOT, args.trace)
            payload["trace"] = {
                "status": "ok",
                "trace": trace_manifest.id,
                "protocols": trace_manifest.protocols,
            }
        if args.memory_backend == "openviking":
            if not args.source_path:
                raise SystemExit("--source-path is required for --memory-backend openviking")
            payload["memory_backend"] = validate_openviking_source(
                args.source_path,
                api_base=args.api_base,
                api_key=args.api_key,
                vlm_model=args.vlm_model,
                embedding_model=args.embedding_model,
            )
        if args.benchmark and args.agent:
            payload["run_contract"] = build_run_contract(
                args.benchmark,
                args.agent,
                args.memory_backend,
                getattr(args, "memory_integration", "backend_direct"),
            )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if args.command == "analyze-run":
        run_dir = Path(args.run_dir)
        if (run_dir / "run_config.json").is_file():
            try:
                marker = json.loads((run_dir / "run_config.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                marker = {}
            if marker.get("schema") == "multi-user-run/1":
                from .multi_user_report import import_report
                import_report(run_dir)
                print(str(run_dir))
                return
        analyze_run(run_dir)
        print(str(run_dir))
        return

    if args.command == "score-run":
        payload = score_benchmark_run(args.benchmark, Path(args.run_dir), args.data_path)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if args.command == "run-smoke":
        run_id = args.run_id or f"{args.smoke}-{datetime.now().strftime('%Y%m%d%H%M%S')}"
        storage = RunStorage(Path.cwd() / "runs")
        run_record = RunRecord(
            run_id=run_id,
            source_id=f"smoke:{args.smoke}",
            source_kind="native_workflow",
            operator_targets=[],
            status="running",
            started_at=datetime.now(),
        )
        run_dir = storage.init_run(run_record)
        try:
            result = execute_smoke_skill(args.smoke, run_dir)
            _write_smoke_result(run_dir, result)
            summary = _build_smoke_summary(run_id, args.smoke, result)
            status = summary["status"]
            write_summary(run_dir, summary)
            write_case_results(run_dir, result["validation"].get("stage_results", []))
            run_record.status = status
            run_record.ended_at = datetime.now()
            storage.write_run_record(run_dir, run_record)
        except Exception as exc:
            if run_record.status == "running":
                _archive_run_failure(
                    storage=storage,
                    run_dir=run_dir,
                    run_record=run_record,
                    phase="smoke_execution",
                    status="failed",
                    error=exc,
                    traceback_text=traceback.format_exc(),
                )
            raise
        print(str(run_dir))
        return

    plan = _plan_from_args(args)
    version_overrides = _parse_version_overrides(getattr(args, "version_override", []))

    if args.command == "plan-run":
        payload = asdict(plan)
        planned_contract = build_run_contract(
            args.benchmark,
            args.agent,
            args.memory_backend,
            args.memory_integration,
        )
        planned_trace = build_trace_runtime_config(args, planned_contract)
        if planned_trace is not None:
            _validate_installed_trace_protocols(planned_trace)
            planned_contract["trace_runtime"] = sanitized_trace_config(planned_trace)
        payload["run_contract"] = planned_contract
        payload["execution_spec"] = _execution_options(args).model_dump(mode="json")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    storage = RunStorage(Path.cwd() / "runs")
    benchmark_manifest = load_benchmark_skill(SKILLS_ROOT, args.benchmark)
    agent_manifest = load_agent_skill(SKILLS_ROOT, args.agent)
    run_contract = build_run_contract(
        args.benchmark,
        args.agent,
        args.memory_backend,
        args.memory_integration,
    )
    entrypoint = resolve_benchmark_entrypoint(args.benchmark, getattr(args, "entrypoint", None))
    if entrypoint.entrypoint_kind == "external_runner" and "supported_agents" in entrypoint.metadata:
        supported = entrypoint.metadata["supported_agents"]
        if not isinstance(supported, list) or not supported or not all(
            isinstance(agent, str) and agent.strip() for agent in supported
        ):
            parser.error(f"{args.benchmark}:{entrypoint.entrypoint_id} requires a non-empty list of supported_agents")
        if args.agent not in supported:
            parser.error(
                f"{args.benchmark}:{entrypoint.entrypoint_id} does not support agent {args.agent}. "
                f"Supported agents: {', '.join(supported)}. Omit --entrypoint to use the native runner."
            )
    profiling_config = None
    if args.profiling_config is not None:
        from .profiling_config import load_profiling_config
        profiling_config = load_profiling_config(args.profiling_config)
    if entrypoint.entrypoint_kind == "external_runner" and any(
        getattr(args, name, None) not in (None, 1) for name in ("sample_concurrency", "qa_concurrency", "qa_per_sample", "judge_concurrency")
    ):
        parser.error("QA/Judge concurrency options require a native Workload entrypoint")
    source_kind = (
        "external_benchmark_runner"
        if entrypoint.entrypoint_kind == "external_runner"
        else "benchmark_scenario"
        if entrypoint.entrypoint_kind == "scenario_builder"
        else "benchmark_case_source"
    )
    run_record = RunRecord(
        run_id=plan.run_id,
        source_id=f"{plan.benchmark_id}:{entrypoint.entrypoint_id}" if args.entrypoint else plan.benchmark_id,
        source_kind=source_kind,
        operator_targets=[args.agent],
        benchmark_skill_version=benchmark_manifest.version,
        benchmark_version=plan.benchmark_version,
        agent_id=plan.agent_id,
        agent_skill_version=agent_manifest.version,
        agent_version=plan.agent_version,
        memory_backend=str(run_contract["selection"].get("memory_id") or plan.memory_backend or ""),
        hardware_profile=plan.hardware_profile,
        benchmark_version_policy=benchmark_manifest.version_policy.model_dump(mode="json"),
        agent_version_policy=agent_manifest.version_policy.model_dump(mode="json"),
        version_selection=_build_version_selection(benchmark_manifest, agent_manifest, overrides=version_overrides),
        config=(
            {
                key: value
                for key, value in {
                    "data_path": args.data_path,
                    "memory_integration": args.memory_integration,
                    "memory_plugin_id": run_contract["selection"].get("memory_plugin_id"),
                    "memory_recall_config": run_contract.get("memory_runtime", {}).get("recall_config"),
                    "version_overrides": version_overrides or None,
                    "profiling": ({"mode": profiling_config.mode,
                                   "phases": list(profiling_config.phases),
                                   "hardware": profiling_config.hardware.model_dump(),
                                   "quality_gates": profiling_config.quality_gates.model_dump()}
                                  if profiling_config is not None else None),
                }.items()
                if value
            }
        ),
        status="pending",
    )
    run_record.status = "running"
    run_record.started_at = datetime.now(timezone.utc)
    run_dir = storage.init_run(run_record)
    storage.write_json_record(
        run_dir,
        "records/version_selection.json",
        run_record.version_selection,
    )
    storage.write_json_record(run_dir, "records/run_contract.json", run_contract)
    for target in run_record.version_selection.get("agent", {}).get("targets", []):
        if target.get("selection_error"):
            error = ValueError(target["selection_error"])
            _archive_run_failure(
                storage=storage, run_dir=run_dir, run_record=run_record,
                phase="version_selection", status="failed", error=error,
                traceback_text="".join(traceback.format_exception_only(error)),
                details={"target": target["name"]},
            )
            raise error

    if (
        getattr(args, "trace_mode", "off") == "capture"
        and getattr(args, "trace_deployment", "managed") == "managed"
        and not getattr(args, "trace_output", None)
    ):
        args.trace_output = str(run_dir / "artifacts" / "provider_traces")
    try:
        trace_config = build_trace_runtime_config(args, run_contract)
        if trace_config is not None:
            _validate_installed_trace_protocols(trace_config)
    except Exception as exc:
        _archive_run_failure(
            storage=storage,
            run_dir=run_dir,
            run_record=run_record,
            phase="trace_configuration",
            status="failed",
            error=exc,
            traceback_text=traceback.format_exc(),
        )
        raise
    if trace_config is not None:
        trace_config_payload = sanitized_trace_config(trace_config)
        run_record.config["trace_runtime"] = trace_config_payload
        run_contract["trace_runtime"] = trace_config_payload
        storage.write_run_record(run_dir, run_record)
        storage.write_json_record(
            run_dir,
            "config_snapshot/trace-runtime.json",
            trace_config_payload,
        )
        storage.write_json_record(run_dir, "records/run_contract.json", run_contract)

    if getattr(args, "smoke_gate", None):
        try:
            smoke_result = execute_smoke_skill(args.smoke_gate, run_dir)
            _write_smoke_result(run_dir, smoke_result)
            storage.write_json_record(run_dir, "records/smoke_gate.json", smoke_result)
        except Exception as exc:
            _archive_run_failure(
                storage=storage,
                run_dir=run_dir,
                run_record=run_record,
                phase="smoke_gate",
                status="failed",
                error=exc,
                traceback_text=traceback.format_exc(),
                details={"smoke_id": args.smoke_gate},
            )
            raise
        smoke_status = str(smoke_result["validation"].get("status", "")).lower()
        if smoke_status != "passed":
            summary_record = ReportSummary(
                run_id=run_record.run_id,
                status="failed",
                case_total=0,
                case_passed=0,
                case_failed=0,
                resource_summary={
                    "smoke_gate": {
                        "smoke_id": args.smoke_gate,
                        "issues": smoke_result["validation"].get("issues", []),
                    }
                },
                category_summary={},
            )
            run_record.status = "failed"
            run_record.ended_at = datetime.now(timezone.utc)
            storage.write_run_record(run_dir, run_record)
            write_summary(run_dir, summary_record.model_dump(mode="json"))
            write_case_results(run_dir, smoke_result["validation"].get("stage_results", []))
            analyze_run(run_dir)
            print(str(run_dir))
            return

    if entrypoint.entrypoint_kind == "external_runner":
        output_dir = run_dir / "external_artifacts" / entrypoint.entrypoint_id
        trace_runtime = None
        trace_environment: dict[str, str] = {}
        trace_verification_payload: dict = {"valid": True, "reasons": []}
        trace_metric_rows: list[dict] = []
        try:
            if trace_config is not None:
                trace_runtime = TraceRuntime.prepare(trace_config)
                trace_runtime.start()
                trace_environment = build_trace_environment(
                    run_contract,
                    trace_runtime.bindings(),
                    run_id=run_record.run_id,
                )
            monitor = ResourceMonitor(run_dir / "artifacts" / "monitor", Path.cwd(), "/", "lo")
            monitor.setup_writers()
            env = os.environ.copy()
            env.update(
                {
                    "RUN_ID": plan.run_id,
                    "OUTPUT_DIR": str(output_dir),
                    "DATA_PATH": args.data_path or "",
                    "BENCHMARK_ID": args.benchmark,
                    "AGENT_ID": args.agent,
                    "MEMORY_BACKEND": str(
                        run_contract["selection"].get("memory_id") or ""
                    ),
                    "MEMORY_INTEGRATION": args.memory_integration,
                    "RUN_DIR": str(run_dir),
                }
            )
            env.update(build_external_runner_env(run_record.version_selection))
            env.update(trace_environment)
            env.pop("MEMORY_BENCH_PROFILING_CONFIG", None)
            if profiling_config is not None:
                if args.benchmark in {"production-http-replay", "production-mem0-sample"} and entrypoint.entrypoint_id == "replay":
                    env["MEMORY_BENCH_PROFILING_CONFIG"] = str(args.profiling_config.resolve())
                else:
                    from .profiling_run import mark_phase_unavailable, prepare_phase_sink
                    if profiling_config.mode == "required":
                        raise ValueError("phase_boundary_unavailable")
                    mark_phase_unavailable(prepare_phase_sink(profiling_config, run_dir, run_record.run_id))
            monitor.start_background_sampling()
            try:
                runner_result = execute_external_runner(
                    entrypoint,
                    env=env,
                    cwd=Path.cwd().parent,
                )
            finally:
                monitor.stop_background_sampling()
            cpu_snapshot = monitor.capture_once()
            (run_dir / "logs" / "external_runner.stdout.log").write_text(
                runner_result["stdout"], encoding="utf-8"
            )
            (run_dir / "logs" / "external_runner.stderr.log").write_text(
                runner_result["stderr"], encoding="utf-8"
            )
        except Exception as exc:
            trace_finalize_error = None
            if trace_runtime is not None:
                try:
                    trace_verification_payload, trace_metric_rows = _stop_and_archive_trace_runtime(
                        storage, run_dir, trace_runtime, run_record.run_id
                    )
                except Exception as finalize_exc:
                    trace_finalize_error = finalize_exc
            if run_record.status == "running":
                _archive_run_failure(
                    storage=storage,
                    run_dir=run_dir,
                    run_record=run_record,
                    phase="external_runner_execution",
                    status="failed",
                    error=exc,
                    traceback_text=traceback.format_exc(),
                    details={
                        "entrypoint_id": entrypoint.entrypoint_id,
                        "trace_runtime_finalize_error": str(trace_finalize_error)
                        if trace_finalize_error is not None
                        else None,
                    },
                )
            raise
        if trace_runtime is not None:
            try:
                trace_verification_payload, trace_metric_rows = _stop_and_archive_trace_runtime(
                    storage, run_dir, trace_runtime, run_record.run_id
                )
            except Exception as exc:
                _archive_run_failure(
                    storage=storage,
                    run_dir=run_dir,
                    run_record=run_record,
                    phase="trace_runtime_finalize",
                    status="failed",
                    error=exc,
                    traceback_text=traceback.format_exc(),
                )
                raise
        if output_dir.exists():
            try:
                imported = import_external_result(output_dir)
            except Exception as exc:
                storage.write_json_record(
                    run_dir,
                    "records/external_entrypoint.json",
                    {
                        "entrypoint_id": entrypoint.entrypoint_id,
                        "command": entrypoint.command,
                        "output_dir": str(output_dir),
                        "status": "failed",
                        "exit_code": runner_result["exit_code"],
                        "error": str(exc),
                    },
                )
                case_results = []
                summary_record = ReportSummary(
                    run_id=run_record.run_id,
                    status="failed",
                    case_total=0,
                    case_passed=0,
                    case_failed=0,
                    resource_summary={"external_error": str(exc), "cpu": cpu_snapshot},
                    category_summary={},
                )
            else:
                storage.write_json_record(
                    run_dir,
                    "records/external_entrypoint.json",
                    {
                        "entrypoint_id": entrypoint.entrypoint_id,
                        "command": entrypoint.command,
                        "output_dir": str(output_dir),
                        "status": runner_result["status"],
                        "exit_code": runner_result["exit_code"],
                    },
                )
                write_external_result_summary(run_dir, imported)
                case_results = imported["case_results"]
                imported_validity = imported["summary"].get("run_validity", {}) if isinstance(imported.get("summary"), dict) else {}
                is_valid_run = bool(imported_validity.get("valid", True))
                summary_record = ReportSummary(
                    run_id=run_record.run_id,
                    status=(
                        "partial"
                        if not is_valid_run
                        else "passed" if runner_result["status"] == "passed" else "failed"
                    ),
                    case_total=imported["summary"]["total_questions"],
                    case_passed=imported["summary"]["total_correct"],
                    case_failed=imported["summary"]["total_questions"] - imported["summary"]["total_correct"],
                    resource_summary={
                        "cpu": cpu_snapshot,
                        "token_totals": imported["summary"].get("token_totals", {}),
                        "memory_token_totals": imported["summary"].get("memory_token_totals", {}),
                        "ungraded_count": imported["summary"].get("ungraded_count", 0),
                        "run_validity": imported_validity,
                    },
                    category_summary=imported["summary"].get("accuracy_by_category", {}),
                )
        else:
            storage.write_json_record(
                run_dir,
                "records/external_entrypoint.json",
                {
                    "entrypoint_id": entrypoint.entrypoint_id,
                    "command": entrypoint.command,
                    "output_dir": str(output_dir),
                    "status": "failed",
                    "exit_code": runner_result["exit_code"],
                    "error": f"missing external output dir: {output_dir}",
                },
            )
            case_results = []
            summary_record = ReportSummary(
                run_id=run_record.run_id,
                status="failed",
                case_total=0,
                case_passed=0,
                case_failed=0,
                resource_summary={"external_error": f"missing external output dir: {output_dir}", "cpu": cpu_snapshot},
                category_summary={},
            )
        final_status = summary_record.status
        if final_status != "failed" and not trace_verification_payload["valid"]:
            final_status = "invalid"
            summary_record.status = "invalid"
        summary_record.run_validity = {
            **summary_record.run_validity,
            "valid": bool(summary_record.run_validity.get("valid", True))
            and trace_verification_payload["valid"],
            "trace_runtime": trace_verification_payload,
        }
        summary_record.resource_summary["trace_runtime"] = (
            json.loads((run_dir / "records" / "trace_runtime_summary.json").read_text(encoding="utf-8"))
            if trace_runtime is not None
            else {"mode": "off"}
        )
        run_record.status = final_status
        run_record.ended_at = datetime.now(timezone.utc)
        storage.write_run_record(run_dir, run_record)
        write_summary(run_dir, summary_record.model_dump(mode="json"))
        write_case_results(run_dir, case_results)
        analyze_run(run_dir)
        print(str(run_dir))
        return

    cases_payload = _prepare_native_cases(
        args=args,
        entrypoint=entrypoint,
        run_record=run_record,
        run_dir=run_dir,
        storage=storage,
    )
    declared_source_kind = str(cases_payload.get("source_kind", "") or "")
    if declared_source_kind:
        run_record.source_kind = declared_source_kind
        storage.write_run_record(run_dir, run_record)
    try:
        cases = [
            CaseRecord(run_id=run_record.run_id, **item)
            for item in cases_payload.get("cases", [])
        ]
        steps = [StepRecord(**item) for item in cases_payload.get("steps", [])]
        execution_spec = _execution_options(args, cases_payload.get("execution_spec", {}))
        cases_payload["execution_spec"] = execution_spec.model_dump(mode="json")
        run_record.config.update(sample_concurrency=execution_spec.sample_concurrency,
                                 qa_concurrency=execution_spec.qa_concurrency,
                                 qa_per_sample=execution_spec.qa_per_sample,
                                 judge_concurrency=execution_spec.judge_concurrency)
        storage.write_run_record(run_dir, run_record)
        storage.write_json_record(run_dir, "records/execution_spec.json", cases_payload["execution_spec"])
        storage.write_json_record(run_dir, "records/composed_run_plan.json", cases_payload)
        sample_environments = (json.loads(args.sample_runtime_config.read_text())
                               if args.sample_runtime_config else {})
        gateways = json.loads(os.environ.get("MEMORY_BENCH_DEPLOYED_SAMPLE_GATEWAYS", "[]"))
        client_environments = gateways or None
        if sample_environments:
            client_environments = [sample_environments.get(
                case.source_metadata.get("sample_id") or case.reference.get("sample_id"), {}
            ) for case in cases]
        recall_config = run_contract.get("memory_runtime", {}).get("recall_config")
        if sample_environments and recall_config:
            sample_ids = {case.source_metadata.get("sample_id") or case.reference.get("sample_id") for case in cases}
            sample_recall_config = {}
            for sample in sorted(sample_ids.intersection(sample_environments)):
                environment = sample_environments[sample]
                effective = {key: environment.get(key, value) for key, value in recall_config.items()}
                if effective != recall_config:
                    sample_recall_config[sample] = effective
            if sample_recall_config:
                run_contract["memory_runtime"]["sample_recall_config"] = sample_recall_config
                run_record.config["sample_memory_recall_config"] = sample_recall_config
                storage.write_json_record(run_dir, "records/run_contract.json", run_contract)
                storage.write_run_record(run_dir, run_record)
        from .deployment_context import CONTEXT, finalize_deployment_context, native_execution_protocol
        if (run_dir / CONTEXT).exists():
            context = json.loads((run_dir / CONTEXT).read_text())
            from .deployment_context import write_build_identity
            write_build_identity(run_dir)
            policy_path = run_dir / "records/declared_policy.json"
            protocol = native_execution_protocol(context, cases=cases, steps=steps,
                declared_policy=json.loads(policy_path.read_text()) if policy_path.exists() else None,
                execution=execution_spec, run_contract=run_contract, entrypoint=entrypoint.entrypoint_id,
                profiling=profiling_config.model_dump(mode="json") if profiling_config else None,
                trace=trace_config.model_dump(mode="json") if trace_config else None,
                client_environments=client_environments)
            finalize_deployment_context(run_dir, execution_protocol=protocol)
            run_record.config["model_mode"] = context["model_mode"]
            storage.write_run_record(run_dir, run_record)
    except Exception as exc:
        _archive_run_failure(
            storage=storage,
            run_dir=run_dir,
            run_record=run_record,
            phase="run_plan_validation",
            status="failed",
            error=exc,
            traceback_text=traceback.format_exc(),
        )
        raise
    resolved_memory_id = str(run_contract["selection"].get("memory_id") or "").strip() or None
    runtime_context = WorkflowRuntimeContext(
        run_id=run_record.run_id,
        run_dir=str(run_dir),
        benchmark_id=str(run_contract["selection"]["benchmark_id"]),
        agent_id=str(run_contract["selection"]["agent_id"]),
        memory_id=resolved_memory_id,
        memory_integration=args.memory_integration,
        memory_plugin_id=str(run_contract["selection"].get("memory_plugin_id") or "") or None,
        run_contract=run_contract,
        version_selection=run_record.version_selection,
        sample_environments=sample_environments,
    )

    if gateways and (runtime_context.sample_environments or execution_spec.sample_concurrency < 2
                     or runtime_context.memory_plugin_id not in MANAGED_GATEWAYS):
        raise ValueError("Managed sample Gateways require a supported parallel plugin run")
    sample_plans = _sample_finalize_plans(cases, steps) if gateways or runtime_context.sample_environments else None
    completed_samples = {} if gateways else None

    def finalize_sample(sample, gateway):
        payload = _run_plugin_finalize(runtime_context, finalize_inputs=sample_plans[sample])[0]
        payload["gateway_container"] = gateway[MANAGED_GATEWAYS[runtime_context.memory_plugin_id][0]]
        completed_samples[sample] = payload
        if payload.get("state") != "completed" or payload.get("status") != "ok":
            raise RuntimeError(f"Could not restore the Gateway after sample {sample}")

    trace_runtime = None
    trace_environment: dict[str, str] = {}
    trace_verification_payload: dict = {"valid": True, "reasons": []}
    trace_metric_rows: list[dict] = []
    if trace_config is not None:
        try:
            trace_runtime = TraceRuntime.prepare(trace_config)
            trace_runtime.start()
            trace_environment = build_trace_environment(
                run_contract,
                trace_runtime.bindings(),
                run_id=run_record.run_id,
            )
        except Exception as exc:
            if trace_runtime is not None:
                trace_runtime.stop()
            _archive_run_failure(
                storage=storage,
                run_dir=run_dir,
                run_record=run_record,
                phase="trace_runtime_start",
                status="failed",
                error=exc,
                traceback_text=traceback.format_exc(),
            )
            raise

    phase_sink = None
    profile_trace_cursor = None
    profile_trace_started = None
    if profiling_config is not None:
        from .profiling_run import prepare_phase_sink
        phase_sink = prepare_phase_sink(profiling_config, run_dir, run_record.run_id)
        if profiling_config.internal_trace.source == "file":
            from .profiling_trace_import import _stage_map, capture_trace_cursor
            _stage_map(profiling_config.internal_trace.stage_map)
            profile_trace_cursor = capture_trace_cursor(profiling_config.internal_trace.path)
            profile_trace_started = datetime.now(timezone.utc)
    monitor = ResourceMonitor(run_dir / "artifacts" / "monitor", Path.cwd(), "/", "lo")
    monitor.setup_writers()
    monitor.start_background_sampling()
    workflow_output = None
    execution_error: BaseException | None = None
    execution_traceback = ""
    plugin_finalize_payload = None
    lifecycle_case = None
    lifecycle_step = None
    lifecycle_result = None
    lifecycle_traces: list[TraceEventRecord] = []
    lifecycle_metric = None
    trace_finalize_error: BaseException | None = None
    token_context = token_usage.context(runtime_context)
    token_usage.best_effort(token_usage.initialize, token_context)
    from . import token_collectors
    collection_run = token_collectors.start(token_context)
    try:
        with adapter_environment(trace_environment):
            workflow_output = execute_cases(
                run_id=run_record.run_id,
                agent_id=args.agent,
                memory_id=resolved_memory_id,
                runtime_context=runtime_context,
                cases=cases,
                steps=steps,
                execution_spec=execution_spec,
                run_dir=run_dir,
                phase_sink=phase_sink,
                target_ids=list(phase_sink.session.targets) if phase_sink else None,
                **({"sample_gateways": gateways, "finalize_sample": finalize_sample} if gateways else {}),
            )
    except Exception as exc:
        execution_error = exc
        execution_traceback = traceback.format_exc()
    finally:
        try:
            with adapter_environment(trace_environment):
                (
                    plugin_finalize_payload,
                    lifecycle_case,
                    lifecycle_step,
                    lifecycle_result,
                    lifecycle_traces,
                    lifecycle_metric,
                ) = _run_plugin_finalize(
                    runtime_context,
                    sample_plans=sample_plans,
                    **({"completed_samples": completed_samples} if gateways else {}),
                )
        finally:
            token_collectors.finish(collection_run)
            if token_usage.enabled():
                token_usage.best_effort(token_usage.rebuild, run_dir)
            monitor.stop_background_sampling()
            if profile_trace_cursor is not None:
                try:
                    from .profiling_trace_import import TraceRunScope, import_trace
                    import_trace(profiling_config.internal_trace.path, profile_trace_cursor,
                        TraceRunScope(run_record.run_id,
                            {target.physical_instance_id for target in phase_sink.session.targets.values()},
                            set(), set(), profile_trace_started, datetime.now(timezone.utc),
                            profiling_config.internal_trace.max_raw_bytes),
                        profiling_config.internal_trace.stage_map, run_dir)
                except Exception as exc:
                    if execution_error is None:
                        execution_error = exc
                        execution_traceback = traceback.format_exc()
            if trace_runtime is not None:
                try:
                    trace_verification_payload, trace_metric_rows = _stop_and_archive_trace_runtime(
                        storage, run_dir, trace_runtime, run_record.run_id
                    )
                except BaseException as exc:
                    trace_finalize_error = exc
        if plugin_finalize_payload is not None:
            storage.write_json_record(
                run_dir,
                "records/memory_plugin_finalize.json",
                plugin_finalize_payload,
            )
    cpu_snapshot = monitor.capture_once()

    if execution_error is not None:
        _archive_run_failure(
            storage=storage,
            run_dir=run_dir,
            run_record=run_record,
            phase="runtime_execution",
            status="failed",
            error=execution_error,
            traceback_text=execution_traceback,
            details={
                "memory_plugin_finalize": plugin_finalize_payload or {},
                "trace_runtime_finalize_error": str(trace_finalize_error)
                if trace_finalize_error is not None
                else None,
            },
        )
        raise execution_error.with_traceback(execution_error.__traceback__)

    if trace_finalize_error is not None:
        _archive_run_failure(
            storage=storage,
            run_dir=run_dir,
            run_record=run_record,
            phase="trace_runtime_finalize",
            status="failed",
            error=trace_finalize_error,
            traceback_text="",
        )
        raise trace_finalize_error

    assert workflow_output is not None
    if lifecycle_case is not None:
        cases.append(lifecycle_case)
    if lifecycle_step is not None:
        steps.append(lifecycle_step)
    if lifecycle_result is not None:
        workflow_output["step_results"].append(lifecycle_result)
        attempt = StepResultRecord(**{
            key: getattr(lifecycle_result, key) for key in
            ("step_result_id", "step_id", "attempt", "status", "exit_code",
             "started_at", "ended_at", "duration_ms")})
        for key in ("started_at", "ended_at"):
            stamp = getattr(attempt, key)
            if stamp is not None:
                setattr(attempt, key, stamp.astimezone(timezone.utc))
        workflow_output.setdefault("step_attempts", []).append(attempt)
    workflow_output["traces"].extend(lifecycle_traces)
    if lifecycle_metric is not None:
        workflow_output["metrics"].append(lifecycle_metric)

    judge_results = workflow_output["judge_results"]
    evaluation_summary = _summarize_native_evaluation(
        cases,
        steps,
        judge_results,
        workflow_output["step_results"],
    )
    from .judge_handlers import apply_primary_metric
    evaluation_summary = apply_primary_metric(
        evaluation_summary, cases, judge_results, run_contract.get("judge_runtime") or {})
    finalize_failed = lifecycle_result is not None and lifecycle_result.status == "failed"
    evaluation_summary = _apply_native_run_validity(
        evaluation_summary,
        dict(run_contract.get("evaluation_validity") or {}),
        ["memory_plugin_finalize_failed"] if finalize_failed else [],
    )
    run_validity = evaluation_summary["run_validity"]
    run_validity["trace_runtime"] = trace_verification_payload
    if not trace_verification_payload["valid"]:
        run_validity["valid"] = False
        run_validity.setdefault("reasons", []).extend(
            f"trace_runtime:{reason}" for reason in trace_verification_payload["reasons"]
        )
    if not judge_results or evaluation_summary["raw_benchmark_score"] is None:
        final_status = "failed"
    elif not run_validity["valid"] or not trace_verification_payload["valid"]:
        final_status = "invalid"
    else:
        final_status = (
            "passed" if evaluation_summary["case_failed"] == 0 else "partial"
        )
    run_record.status = final_status
    run_record.ended_at = datetime.now(timezone.utc)
    storage.write_run_record(run_dir, run_record)

    storage.write_json_record(run_dir, "records/cases.json", [item.model_dump(mode="json") for item in cases])
    storage.write_json_record(run_dir, "records/steps.json", [item.model_dump(mode="json") for item in steps])
    storage.write_json_record(
        run_dir,
        "records/step_results.json",
        [item.model_dump(mode="json") for item in workflow_output["step_results"]],
    )
    storage.write_json_record(
        run_dir,
        "records/step_attempts.json",
        [item.model_dump(mode="json") for item in workflow_output.get("step_attempts", [])],
    )
    storage.write_json_record(
        run_dir,
        "records/traces.json",
        [item.model_dump(mode="json") for item in workflow_output["traces"]],
    )
    storage.write_json_record(
        run_dir,
        "records/judge_results.json",
        [item.model_dump(mode="json") for item in judge_results],
    )
    storage.write_json_record(
        run_dir,
        "records/artifacts.json",
        [item.model_dump(mode="json") for item in workflow_output["artifacts"]],
    )
    storage.write_json_record(
        run_dir,
        "records/checkpoint_readiness.json",
        {
            "checkpoint_ready_rate": evaluation_summary["checkpoint_ready_rate"],
            "readiness_latency_ms": evaluation_summary["readiness_latency_ms"],
            "runtime_failure_rate": evaluation_summary["runtime_failure_rate"],
            "checkpoints": evaluation_summary["checkpoints"],
        },
    )
    evaluation_metrics = [
        {
            "metric_id": f"{run_record.run_id}-{name.replace('_', '-')}",
            "run_id": run_record.run_id,
            "case_id": None,
            "step_id": None,
            "scope": "run",
            "name": name,
            "value": value,
            "unit": "ratio" if name.endswith("rate") or name == "benchmark_score" else "ms",
            "dimension": {},
        }
        for name, value in (
            ("benchmark_score", evaluation_summary["benchmark_score"]),
            ("raw_benchmark_score", evaluation_summary["raw_benchmark_score"]),
            ("evaluation_coverage", evaluation_summary["evaluation_coverage"]),
            ("checkpoint_ready_rate", evaluation_summary["checkpoint_ready_rate"]),
            ("runtime_failure_rate", evaluation_summary["runtime_failure_rate"]),
            ("readiness_latency_ms", evaluation_summary["readiness_latency_ms"]),
        )
        if value is not None
    ]
    storage.write_json_record(
        run_dir,
        "records/metrics.json",
        [item.model_dump(mode="json") for item in workflow_output["metrics"]]
        + evaluation_metrics
        + trace_metric_rows
        + [
            {
                "metric_id": f"{run_record.run_id}-cpu-idle",
                "run_id": run_record.run_id,
                "case_id": None,
                "step_id": None,
                "scope": "run",
                "name": "cpu_idle_percent",
                "value": cpu_snapshot["summary_util_idle"],
                "unit": "percent",
                "dimension": {},
            }
        ],
    )

    summary_record = ReportSummary(
        run_id=run_record.run_id,
        status=final_status,
        case_total=evaluation_summary["case_total"],
        case_passed=evaluation_summary["case_passed"],
        case_failed=evaluation_summary["case_failed"],
        case_ungraded=evaluation_summary["case_ungraded"],
        primary_metric=evaluation_summary.get("primary_metric", "accuracy"),
        full_score_pass_rate=evaluation_summary.get("full_score_pass_rate"),
        benchmark_score=evaluation_summary["benchmark_score"],
        raw_benchmark_score=evaluation_summary["raw_benchmark_score"],
        evaluation_coverage=evaluation_summary["evaluation_coverage"],
        checkpoint_ready_rate=evaluation_summary["checkpoint_ready_rate"],
        runtime_failure_rate=evaluation_summary["runtime_failure_rate"],
        readiness_latency_ms=evaluation_summary["readiness_latency_ms"],
        run_validity=run_validity,
        resource_summary={
            "cpu": cpu_snapshot,
            "evaluation": evaluation_summary,
            "memory_plugin_finalize": plugin_finalize_payload,
            "trace_runtime": (
                json.loads((run_dir / "records" / "trace_runtime_summary.json").read_text(encoding="utf-8"))
                if trace_runtime is not None
                else {"mode": "off"}
            ),
        },
        category_summary={},
    )
    write_summary(run_dir, summary_record.model_dump(mode="json"))
    write_case_results(
        run_dir,
        _extract_case_result_rows(cases, judge_results, workflow_output["step_results"]),
    )
    finalize_prompt_models(run_dir)
    analyze_run(run_dir)
    print(str(run_dir))


if __name__ == "__main__":
    main()
