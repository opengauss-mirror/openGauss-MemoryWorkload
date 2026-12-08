"""Read-only native archive extraction; no live state or archived code execution."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import re
import tempfile
from statistics import mean

from ..loader import load_benchmark_skill
from ..paths import SKILLS_ROOT
from ..profiling_archive import load_client_events, load_profile_archive
from .schema import canonical_json, sha256_json, validate_document, validate_definition
from .stats import percentile, sample_durations

EXTRACTOR_VERSION = "snapshot/1.2"
TIMING_CONTRACT_VERSION = "attempt/1"
CONTEXT = "records/deployment_context.json"


def _number(value):
    if type(value) not in (int, float):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def _ratio(value):
    value = _number(value)
    return value if value is not None and 0 <= value <= 1 else None


def _identifier(value):
    return (
        value
        if isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}", value)
        else None
    )


def _label(value):
    return (
        value
        if isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+:-]{0,127}", value)
        and not value.startswith(("sk-", "eyJ"))
        else None
    )


def _anonymous(value):
    return "sha256-" + sha256_json(value)


class _Inputs:
    def __init__(self, root):
        self.root = root.resolve()
        self.files = {}

    def read(self, name, default=None):
        path = self.root / name
        if not path.is_file():
            self.files[name] = None
            return default
        if not path.resolve().is_relative_to(self.root):
            raise ValueError("archive_path_escape")
        raw = path.read_bytes()
        self.files[name] = hashlib.sha256(raw).hexdigest()
        value = json.loads(raw)
        canonical_json(value)  # Reject nonfinite JSON numbers too.
        return value

    def track(self, name):
        path = self.root / name
        if not path.is_file():
            self.files[name] = None
        else:
            if not path.resolve().is_relative_to(self.root):
                raise ValueError("archive_path_escape")
            self.files[name] = hashlib.sha256(path.read_bytes()).hexdigest()


def _contract(benchmark):
    if not isinstance(benchmark, str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9_-]{0,63}", benchmark
    ):
        return None
    manifest = load_benchmark_skill(SKILLS_ROOT, benchmark)
    if manifest.id != benchmark or "aggregation" not in manifest.evaluation:
        return None
    return manifest.evaluation


def _reduce_scores(cases, groups, reductions):
    rows = [(groups.get(key, {}), score) for key, score in sorted(cases.items())]
    for reduction in reductions:
        buckets = defaultdict(list)
        for group, score in rows:
            keys = reduction["group_by"]
            if any(group.get(key) is None for key in keys):
                return None
            buckets[tuple(group[key] for key in keys)].append(score)
        rows = [
            (dict(zip(reduction["group_by"], key)), mean(values))
            for key, values in sorted(buckets.items())
        ]
    return float(rows[0][1]) if len(rows) == 1 else None


def _aggregation(evaluation):
    return {
        **evaluation["aggregation"],
        "implementation_sha256": hashlib.sha256(
            inspect.getsource(_reduce_scores).encode("utf-8")
        ).hexdigest(),
    }


def quality_declaration(benchmark: str, evaluation: dict) -> dict | None:
    """Freeze only the installed contract actually selected for this run."""
    trusted = _contract(benchmark)
    keys = ("capability", "primary_metric", "score_kind", "aggregation")
    if not trusted or any(evaluation.get(k) != trusted[k] for k in keys):
        return None
    return {
        "capability": "scored",
        "primary_metric": trusted["primary_metric"],
        "aggregation": _aggregation(trusted),
    }


def recompute_primary(quality: dict) -> float | None:
    """Accept only installed, version-matching mean declarations, never handlers."""
    try:
        validate_definition(quality, "metric-snapshot.schema.json", "quality")
        declaration = quality["aggregation"]
        if not declaration or not quality["cases"]:
            return None
        for path in sorted((SKILLS_ROOT / "benchmarks").glob("*/manifest.yaml")):
            evaluation = _contract(path.parent.name)
            if (
                evaluation
                and declaration == _aggregation(evaluation)
                and quality["score_kind"] == evaluation["score_kind"]
                and quality["primary_metric"] == evaluation["primary_metric"]
            ):
                return _reduce_scores(
                    quality["cases"], quality["groups"], declaration["reductions"]
                )
    except (ValueError, TypeError, KeyError, OSError):
        return None
    return None


def _empty_quality():
    return dict(
        capability="unknown",
        primary_metric=None,
        score_kind=None,
        primary_score=None,
        case_total=None,
        case_graded=None,
        evaluation_coverage=None,
        expected_case_set_sha256=None,
        aggregation=None,
        correctness_checks=[],
        cases={},
        groups={},
    )


def _summary_conflicts(summary, record, quality, counts):
    summaries = [summary]
    resources = summary.get("resource_summary", {})
    evaluation = resources.get("evaluation") if isinstance(resources, dict) else None
    if isinstance(evaluation, dict):
        summaries.append(evaluation)
    for archived in summaries:
        if (
            archived.get("run_id", record.get("run_id")) != record.get("run_id")
            or archived.get("primary_metric", quality["primary_metric"])
            != quality["primary_metric"]
            or any(
                key in archived
                and (type(archived[key]) is not int or archived[key] != count)
                for key, count in counts.items()
            )
        ):
            return True
        if (
            "evaluation_coverage" in archived
            and quality["evaluation_coverage"] is not None
        ):
            coverage = _ratio(archived["evaluation_coverage"])
            if coverage is None or round(coverage, 4) != round(
                quality["evaluation_coverage"], 4
            ):
                return True
        for key in ("raw_benchmark_score", "benchmark_score", "full_score_pass_rate"):
            if archived.get(key) is None:
                continue  # Invalid runs deliberately suppress benchmark_score.
            actual = _ratio(archived[key])
            if key == "full_score_pass_rate":
                graded = counts["case_passed"] + counts["case_failed"]
                expected = counts["case_passed"] / graded if graded else None
            else:
                expected = quality["primary_score"]
            if actual is None or expected is None:
                return True
            # The native binary summary rounds accuracy to four places; handler
            # aggregates (e.g. continuous BEAM) retain the full primary score.
            if key == "full_score_pass_rate" or quality["score_kind"] == "binary":
                actual, expected = round(actual, 4), round(expected, 4)
            if actual != expected:
                return True
    return False


def _quality(inputs, record, protocol, contract, summary):
    quality = _empty_quality()
    if protocol and protocol["quality"]["capability"] == "performance_only":
        declared = protocol["quality"]["correctness_checks"]
        observed = inputs.read("reports/correctness_checks.json", [])
        if len({c["id"] for c in declared}) != len(declared) or len(
            {c["id"] for c in observed}
        ) != len(observed):
            raise ValueError("duplicate_check_id")
        by_id = {item["id"]: item for item in observed}
        quality.update(
            capability="performance_only",
            correctness_checks=[
                dict(
                    id=check["id"],
                    state="unavailable",
                    observed=None,
                    reason="check_not_executed",
                )
                for check in declared
            ],
        )
        for result in quality["correctness_checks"]:
            item = by_id.get(result["id"])
            if item:
                validate_definition(
                    item, "deployment-context.schema.json", "check_result"
                )
                result.update(item)
                result["reason"] = (
                    None if item["state"] == "passed" else "check_" + item["state"]
                )
                declaration = next(c for c in declared if c["id"] == result["id"])
                value = item["observed"]
                if item["state"] != "unavailable" and value is not None:
                    threshold = declaration["threshold"]
                    if isinstance(value, bool) != isinstance(threshold, bool):
                        raise ValueError("incompatible_check_types")
                    passed = {
                        "eq": value == threshold,
                        "gte": value >= threshold,
                        "lte": value <= threshold,
                    }[declaration["operator"]]
                    result.update(
                        state=(
                            "passed"
                            if passed and item["state"] == "passed"
                            else "failed"
                        ),
                        reason=(
                            None
                            if passed and item["state"] == "passed"
                            else "check_failed"
                        ),
                    )
                elif item["state"] == "passed":
                    result.update(
                        state="unavailable", reason="check_observation_unavailable"
                    )
        return dict(state="completed", reason=None, payload=quality)
    cases = inputs.read("records/cases.json")
    results = inputs.read("reports/case_results.json")
    if cases is None or results is None:
        return dict(
            state="unavailable", reason="quality_artifacts_unavailable", payload=quality
        )
    if not isinstance(cases, list) or not isinstance(results, list):
        raise ValueError("invalid_quality_input")
    expected = [case for case in cases if case.get("judge_mode", "builtin") != "none"]
    expected_hash = (
        sha256_json(
            sorted(
                [{k: v for k, v in c.items() if k != "run_id"} for c in expected],
                key=lambda c: c["case_id"],
            )
        )
        if expected
        else None
    )
    quality.update(
        case_total=len(expected),
        case_graded=0,
        evaluation_coverage=0 if expected else None,
        expected_case_set_sha256=expected_hash,
    )
    evaluation = _contract(record.get("benchmark_id"))
    if (
        not evaluation
        or quality_declaration(
            record.get("benchmark_id"), contract.get("evaluation", {})
        )
        is None
    ):
        return dict(
            state="unavailable", reason="aggregation_unavailable", payload=quality
        )
    quality.update(
        primary_metric=evaluation["primary_metric"],
        score_kind=evaluation["score_kind"],
        aggregation=_aggregation(evaluation),
    )
    by_case = {case["case_id"]: case for case in expected}
    if len(by_case) != len(expected) or len({r["case_id"] for r in results}) != len(
        results
    ):
        raise ValueError("duplicate_quality_case")
    passed = failed = 0
    for result in results:
        case = by_case.get(result["case_id"])
        if case is None:
            # Setup cases are archived too, but must explicitly disable judging.
            if any(
                c["case_id"] == result["case_id"] and c.get("judge_mode") == "none"
                for c in cases
            ):
                continue
            raise ValueError("unexpected_quality_case")
        passed += result.get("passed") is True
        failed += result.get("passed") is False
        score = (
            (int(result["passed"]) if type(result.get("passed")) is bool else None)
            if quality["score_kind"] == "binary"
            else _ratio(result.get("score"))
        )
        if score is None:
            continue
        key = _anonymous(case["case_id"])
        quality["cases"][key] = score
        reference, metadata = case.get("reference", {}), case.get("source_metadata", {})
        quality["groups"][key] = {
            name: _anonymous(value) if value is not None else None
            for name, value in [
                ("sample", reference.get("sample_id", metadata.get("sample_id"))),
                ("category", reference.get("category", metadata.get("category"))),
            ]
        }
    graded = len(quality["cases"])
    quality.update(
        case_graded=graded,
        evaluation_coverage=graded / len(expected) if expected else None,
    )
    if graded:
        quality["primary_score"] = recompute_primary(quality)
        if quality["primary_score"] is not None:
            quality["capability"] = "scored"
    declaration = quality_declaration(
        record.get("benchmark_id"), contract.get("evaluation", {})
    )
    if protocol and any(
        protocol["quality"][key] != declaration[key] for key in declaration
    ):
        quality["capability"] = "unknown"
        return dict(
            state="unavailable", reason="frozen_quality_mismatch", payload=quality
        )
    declared_counts = {
        "case_total": len(expected),
        "case_graded": graded,
        "case_ungraded": len(expected) - graded,
        "case_passed": passed,
        "case_failed": failed,
    }
    if _summary_conflicts(summary, record, quality, declared_counts):
        quality["capability"] = "unknown"
        return dict(
            state="unavailable", reason="quality_summary_mismatch", payload=quality
        )
    mismatch = protocol and protocol["expected_case_set_sha256"] != expected_hash
    reason = (
        "expected_case_set_mismatch"
        if mismatch
        else (
            "quality_scores_unavailable" if quality["capability"] == "unknown" else None
        )
    )
    if mismatch:
        quality["capability"] = "unknown"
    return dict(
        state="unavailable" if reason else "completed", reason=reason, payload=quality
    )


def _intervals(windows):
    merged = []
    for start, end in sorted(windows):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _metric(values, count, succeeded, seconds, run_id, name):
    samples, truncated = sample_durations(values, run_id=run_id, metric=name)
    return dict(
        count=count,
        duration_count=len(values),
        success_rate=succeeded / count if count else None,
        qps=count / seconds if seconds else None,
        p50_ms=percentile(values, 0.5),
        p95_ms=percentile(values, 0.95),
        p99_ms=percentile(values, 0.99),
        samples_ms=samples,
        samples_truncated=truncated,
    )


def _profiling(inputs, record):
    analysis = inputs.read("reports/profiling_analysis.json", {})
    if not analysis.get("overall"):
        return dict(state="unavailable", reason="profiling_unavailable", payload=None)
    names = [
        "phase_events.jsonl",
        "target_registry.json",
        "profiling/collector_status.json",
        "profiling_client_events.jsonl",
        "run_config.json",
    ]
    for name in names:
        inputs.track(name)
    run_config = inputs.read("run_config.json", {})
    replay_config = inputs.read("external_artifacts/replay/run_config.json", {})
    if run_config.get("schema") == "multi-user-run/1":
        return dict(
            state="unavailable", reason="unsupported_profiling_source", payload=None
        )
    replay = replay_config.get("schema") == "production-replay-config/1"
    native = bool(inputs.files["profiling_client_events.jsonl"])
    if replay and native:
        return dict(state="unavailable", reason="ambiguous_client_events", payload=None)
    if replay:
        inputs.track("external_artifacts/replay/request_events.jsonl")
    if not native and not (
        replay and inputs.files["external_artifacts/replay/request_events.jsonl"]
    ):
        return dict(
            state="unavailable", reason="client_events_unavailable", payload=None
        )
    final = inputs.read("records/step_results.json", [])
    if native and any(
        type(row.get("attempt")) is int and row["attempt"] > 1 for row in final
    ):
        # Current native client events summarize only the final attempt. Do not
        # advertise them as complete requests; the full step archive can fall back.
        return dict(state="unavailable", reason="incomplete_retry_events", payload=None)
    archive = load_profile_archive(inputs.root)
    if archive is None:
        return dict(
            state="unavailable", reason="phase_boundary_unavailable", payload=None
        )
    clients = load_client_events(inputs.root)
    metrics = {}
    for name, operation in [
        ("ingest", "add"),
        ("drain", "drain"),
        ("recall", "search"),
    ]:
        if name not in analysis["overall"]:
            continue
        windows = _intervals(
            [
                (p.start_utc, p.end_utc)
                for p in archive.phases
                if p.phase_id == name and not p.warmup and p.state != "not_applicable"
            ]
        )
        if not windows:
            continue
        selected = {
            (c.instance_id, c.user_id, c.request_id, c.operation): c
            for c in clients
            if c.run_id == record["run_id"]
            and c.operation == operation
            and c.started_utc is not None
            and any(start <= c.started_utc < end for start, end in windows)
        }
        if not selected:
            continue
        events = sorted(
            selected.values(), key=lambda c: (c.started_utc, c.request_id or "")
        )
        durations = [
            value
            for c in events
            if (value := _number(c.duration_ms)) is not None and value >= 0
        ]
        seconds = sum((end - start).total_seconds() for start, end in windows)
        metrics[name] = _metric(
            durations,
            len(events),
            sum(c.status == "ok" for c in events),
            seconds,
            record["run_id"],
            name,
        )
    return dict(
        state="completed" if metrics else "unavailable",
        reason=None if metrics else "phase_events_unavailable",
        payload=metrics or None,
    )


def _time(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def _steps(inputs, record):
    steps = inputs.read("records/steps.json", [])
    final_results = inputs.read("records/step_results.json", [])
    results = inputs.read("records/step_attempts.json", final_results)
    by_id = {s["step_id"]: s for s in steps}
    if len(by_id) != len(steps):
        raise ValueError("duplicate_step")
    metrics = defaultdict(list)
    seen = set()
    for result in results:
        if result["status"] not in ("passed", "failed"):
            continue
        if type(result.get("attempt")) is not int or result["attempt"] < 1:
            raise ValueError("invalid_step_attempt")
        step = by_id.get(result["step_id"])
        if step is None:
            raise ValueError("unknown_step")
        key = (result["step_id"], result["attempt"])
        if key in seen:
            raise ValueError("duplicate_step_attempt")
        seen.add(key)
        kind = step["operator_kind"]
        action = step.get("inputs", {}).get("action") or (
            "run" if kind == "agent" else "execute"
        )
        name = f"step:{kind}:{action}"
        if not re.fullmatch(r"step:[a-z_]+:[a-zA-Z0-9_.-]+", name):
            raise ValueError("invalid_step_action")
        metrics[name].append(result)
    output = {}
    for name, rows in metrics.items():
        durations = [
            value
            for row in rows
            if (value := _number(row.get("duration_ms"))) is not None and value >= 0
        ]
        windows = [
            (_time(row.get("started_at")), _time(row.get("ended_at"))) for row in rows
        ]
        valid = all(
            start is not None and end is not None and start <= end
            for start, end in windows
        )
        seconds = (
            (
                max(end for _, end in windows) - min(start for start, _ in windows)
            ).total_seconds()
            if valid
            else None
        )
        output[name] = _metric(
            durations,
            len(rows),
            sum(r["status"] == "passed" for r in rows),
            seconds,
            record["run_id"],
            name,
        )
    attempts = defaultdict(set)
    for row in results:
        if row["status"] in ("passed", "failed"):
            attempts[row["step_id"]].add(row["attempt"])
    if any(
        min(values) != 1 or len(values) != max(values) for values in attempts.values()
    ):
        return dict(
            state="unavailable", reason="incomplete_step_attempts", payload=None
        )
    if inputs.files["records/step_attempts.json"]:
        by_step = {row["step_id"]: row for row in results}
        finished = {row["step_id"] for row in final_results if row["status"] in ("passed", "failed")}
        if attempts.keys() != finished or any(
            row["status"] in ("passed", "failed")
            and (
                row["step_id"] not in by_step
                or any(
                    row.get(key) != by_step[row["step_id"]].get(key)
                    for key in ("attempt", "status", "duration_ms")
                )
            )
            for row in final_results
        ):
            return dict(
                state="unavailable", reason="inconsistent_step_attempts", payload=None
            )
    return dict(
        state="completed" if output else "unavailable",
        reason=None if output else "step_timing_unavailable",
        payload=output or None,
    )


def _extract(function, *args):
    try:
        return function(*args)
    except Exception:
        # Inputs can contain business text and credentials; never export exception text.
        return dict(
            state="failed",
            reason="invalid_" + function.__name__.lstrip("_") + "_input",
            payload=None,
        )


def workload_key(workload: dict) -> str:
    validate_definition(workload, "metric-snapshot.schema.json", "workload")
    return sha256_json(workload)


def build_snapshot(run_dir: Path) -> dict:
    inputs = _Inputs(Path(run_dir))
    extractors = []

    def read_object(name, identity):
        try:
            value = inputs.read(name)
            if value is not None and not isinstance(value, dict):
                raise ValueError("invalid_object")
            return value
        except Exception:
            extractors.append(
                dict(
                    id=identity, state="failed", reason="invalid_" + identity + "_input"
                )
            )
            return None

    record = read_object("run.json", "run") or {}
    analysis = read_object("reports/analysis.json", "analysis") or {}
    summary = read_object("reports/summary.json", "summary") or {}
    context = read_object(CONTEXT, "context")
    contract = read_object("records/run_contract.json", "contract") or {}
    source = record.get("source_id")
    benchmark = source.split(":", 1)[0] if isinstance(source, str) else None
    selection = contract.get("selection", {})
    if (
        not isinstance(selection, dict)
        or selection.get("benchmark_id", benchmark) != benchmark
    ):
        benchmark = None
        extractors.append(
            dict(id="workload", state="failed", reason="benchmark_identity_mismatch")
        )
    record["benchmark_id"] = benchmark
    for key in ("config", "environment", "version_selection"):
        if not isinstance(record.get(key, {}), dict):
            extractors.append(
                dict(id="run_metadata", state="failed", reason="invalid_run_metadata")
            )
            record[key] = {}
    if context is not None:
        try:
            validate_document(context, "deployment-context.schema.json")
        except ValueError:
            context = None
            extractors.append(
                dict(id="context", state="failed", reason="invalid_context_input")
            )
    protocol = (
        context["protocol"]
        if context and context["protocol_status"] == "frozen"
        else None
    )
    reason = "context_not_frozen" if context else "context_unavailable"
    if protocol:
        models = list(protocol["models"].values())
        if protocol["quality"]["capability"] != "performance_only":
            models.append(protocol["quality"]["judge"])
        reason = (
            "model_unverified"
            if not models or any(m is None or m["status"] != "verified" for m in models)
            else None
        )
        if reason is None and protocol["controls_status"] != "verified":
            reason = "controls_unverified"
    extractors.append(
        dict(
            id="protocol", state="unavailable" if reason else "completed", reason=reason
        )
    )
    quality = _extract(_quality, inputs, record, protocol, contract, summary)
    profile = _extract(_profiling, inputs, record)
    steps = _extract(_steps, inputs, record) if not profile["payload"] else None
    for name, result in [
        ("quality", quality),
        ("profiling", profile),
        ("step_timing", steps),
    ]:
        if result is not None:
            extractors.append(
                dict(id=name, state=result["state"], reason=result["reason"])
            )
    run_id = _identifier(record.get("run_id")) or "unknown-run"
    evidence = record.get("environment", {}).get("experiment_evidence", {})
    if not isinstance(evidence, dict):
        evidence = {}
    run_validity = summary.get("run_validity", {})
    valid = (
        record.get("status") in ("passed", "partial")
        and summary.get("status") in ("passed", "partial")
        and isinstance(run_validity, dict)
        and run_validity.get("valid", True) is True
        and summary.get("run_id", record.get("run_id")) == record.get("run_id")
    )
    status = record.get("status")
    validity = dict(
        valid=valid if status in ("passed", "partial", "failed", "invalid") else None,
        excluded_reason=(
            None
            if valid
            else (
                "run_invalid"
                if status in ("passed", "partial", "failed", "invalid")
                else "run_incomplete"
            )
        ),
    )
    if quality["reason"] in (
        "quality_summary_mismatch",
        "frozen_quality_mismatch",
        "expected_case_set_mismatch",
    ):
        validity.update(valid=False, excluded_reason=quality["reason"])
    hardware = (
        context["hardware"]
        if context
        else dict(
            profile=None,
            facts=dict(
                cpu_model=None, logical_cpus=None, memory_gib=None, arch=None, os=None
            ),
        )
    )
    limits = (
        context["execution"]
        if context
        else {
            key: (
                record.get("config", {}).get(key)
                if type(record.get("config", {}).get(key)) is int
                and record["config"][key] > 0
                else None
            )
            for key in ("sample_concurrency", "qa_concurrency", "judge_concurrency")
        }
    )
    profiling = record.get("config", {}).get("profiling", {})
    phases = profiling.get("phases", []) if isinstance(profiling, dict) else []
    if not isinstance(phases, list):
        phases = []
    version = _label(record.get("benchmark_version"))
    # LoCoMo has no upstream release tag. Preserve that fact in the raw record,
    # and identify the frozen implementation by its recorded, namespaced skill version.
    if (record.get("benchmark_version") is None and benchmark == "locomo" and protocol
            and protocol["benchmark_implementation_sha256"]
            and any("source" in m for m in protocol["models"].values())):
        selection = record.get("version_selection", {}).get("benchmark")
        targets = selection.get("targets") if isinstance(selection, dict) else None
        skill = _label(record.get("benchmark_skill_version"))
        if (skill and isinstance(targets, list) and len(targets) == 1 and isinstance(targets[0], dict)
                and targets[0].get("scope") == "benchmark_tooling" and not targets[0].get("selected_version")
                and isinstance(targets[0].get("resolved_default"), dict)
                and targets[0]["resolved_default"].get("status") == "no_official_release_tag_found"):
            version = _label("skill-" + skill)
    work = dict(
        benchmark_id=_identifier(record.get("benchmark_id")),
        benchmark_version=version,
        dataset_sha256=context["dataset_sha256"] if context else None,
        hardware_profile=hardware["profile"],
        model_mode=context["model_mode"] if context else None,
        memory_integration=record.get("config", {}).get("memory_integration"),
        execution=limits,
        topology=context["topology"] if context else None,
        profiling_phases=sorted(
            {
                p
                for p in phases
                if isinstance(p, str) and p in ("ingest", "drain", "recall")
            }
        ),
        protocol_sha256=sha256_json(protocol) if protocol else None,
    )
    if work["memory_integration"] not in ("backend_direct", "agent_plugin"):
        work["memory_integration"] = None
    variant = dict(
        versions={"agent": _label(record.get("agent_version"))},
        image_ids=context["image_ids"] if context else {},
        deployment_config_sha256=(
            context["deployment_config_sha256"] if context else None
        ),
        config_hashes=context["config_hashes"] if context else {},
    )
    for section in record.get("version_selection", {}).values():
        if isinstance(section, dict):
            targets = section.get("targets", [])
            for target in targets if isinstance(targets, list) else []:
                if not isinstance(target, dict):
                    continue
                if target.get("scope") in ("system_under_test", "memory_backend"):
                    name = _identifier(target.get("name"))
                    if name:
                        variant["versions"][name] = _label(
                            target.get("selected_version")
                        )
    times = {
        key: stamp.isoformat() if (stamp := _time(record.get(key))) else None
        for key in ("started_at", "ended_at")
    }
    failure = evidence.get("failure_kind")
    if failure not in (None, "system_failure", "harness_failure", "unknown_failure"):
        failure = "unknown_failure"
    if failure is None and status in ("failed", "invalid"):
        failure = "unknown_failure"
    if failure is not None:
        validity.update(valid=False, excluded_reason="execution_failure")
    state_verified = (
        evidence.get("state_verified")
        if type(evidence.get("state_verified")) is bool
        else None
    )
    if state_verified:
        state = protocol["state"] if protocol else {}
        expected = state.get("expected_digest")
        prepared = context["preparation_result"]["state_digest"] if context else None
        initial, post = evidence.get("state_digest"), evidence.get("post_state_digest")
        if state.get("policy") == "carry_over" or failure is not None:
            state_verified = False
            reason = "state_evidence_mismatch"
        elif not all(
            isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)
            for value in (expected, prepared, initial, post)
        ):
            state_verified = None
            reason = "state_evidence_unavailable"
        elif (
            expected != prepared
            or expected != initial
            or (state.get("policy") == "read_only_seeded" and initial != post)
        ):
            state_verified = False
            reason = "state_evidence_mismatch"
        else:
            reason = None
        if reason:
            extractors.append(dict(id="state", state="unavailable", reason=reason))
            if state_verified is False:
                validity.update(valid=False, excluded_reason=reason)
    resources = {}
    resource_summary = analysis.get("resource_summary", {})
    if not isinstance(resource_summary, dict):
        resource_summary = {}
    for key in ("cpu_mean_pct", "mem_used_peak_mb"):
        value = _number(resource_summary.get(key))
        resources[key] = value if value is not None and value >= 0 else None
    if resources["cpu_mean_pct"] is None:
        idle = _number(resource_summary.get("cpu_idle_avg"))
        resources["cpu_mean_pct"] = (
            100 - idle if idle is not None and 0 <= idle <= 100 else None
        )
    performance = (
        dict(source="profiling", metrics=profile["payload"])
        if profile["payload"]
        else (
            dict(source="step_timing", metrics=steps["payload"])
            if steps and steps["payload"]
            else dict(source="unavailable", metrics={})
        )
    )
    snapshot = dict(
        schema="metric-snapshot/1",
        run_id=run_id,
        created_from=dict(
            extractor_version=EXTRACTOR_VERSION,
            files=dict(sorted(inputs.files.items())),
        ),
        fingerprint=dict(workload=work, variant=variant),
        protocol=protocol,
        hardware=hardware,
        execution=dict(
            **times,
            failure_kind=failure,
            state_verified=state_verified,
            declared_policy_sha256=(
                context["declared_policy_sha256"] if context else None
            ),
        ),
        validity=validity,
        quality=quality["payload"] or _empty_quality(),
        performance=performance,
        resources=resources,
        extractors=extractors,
    )
    if protocol and any("source" in m for m in protocol["models"].values()):
        for gap in control_gaps(snapshot):
            extractors.append(dict(id="control_" + gap, state="unavailable", reason=gap))
    validate_document(snapshot, "metric-snapshot.schema.json")
    return snapshot


def write_snapshot(run_dir: Path) -> dict:
    path = Path(run_dir) / "reports" / "metric_snapshot.json"
    if not path.parent.resolve().is_relative_to(Path(run_dir).resolve()):
        raise ValueError("invalid_snapshot_path")
    snapshot = build_snapshot(run_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".metric_snapshot-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(canonical_json(snapshot) + "\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return snapshot


def control_gaps(snapshot):
    """Report observed gaps without treating incomplete measurements as evidence."""
    from ..model_identity import ROLES

    protocol = snapshot["protocol"]
    gaps = []
    for role in ROLES:
        if protocol["models"].get(role, {}).get("status") != "verified":
            gaps.append("unverified_" + role)
    if protocol["quality"]["capability"] != "performance_only":
        if (protocol["quality"]["judge"] or {}).get("status") != "verified":
            gaps.append("judge_unverified")
        if snapshot["quality"]["expected_case_set_sha256"] != protocol["expected_case_set_sha256"]:
            gaps.append("expected_case_set_mismatch")
        if snapshot["quality"]["evaluation_coverage"] != 1:
            gaps.append("grading_incomplete")
    for name, value in protocol["measurement"].items():
        if value is None:
            gaps.append("missing_" + name)
    if not protocol["resource_limits"] or any(
        not item["cpus"] or not item["memory_mb"] for item in protocol["resource_limits"].values()
    ):
        gaps.append("resources_unverified")
    if not snapshot["execution"]["state_verified"] or not protocol["state"]["expected_digest"]:
        gaps.append("state_unverified")
    if (protocol["measurement"]["source_policy"] == "step_timing"
            and not snapshot["created_from"]["files"].get("records/step_attempts.json")):
        gaps.append("missing_step_attempts")
    if snapshot["performance"]["source"] != protocol["measurement"]["source_policy"]:
        gaps.append("timing_source_mismatch")
    if not all(snapshot["hardware"]["facts"].values()):
        gaps.append("hardware_unverified")
    return gaps
