from copy import deepcopy
import json
import shutil

import pytest

from flywheel_fixtures import native_run, profiling, put
from memory_bench_platform.flywheel.schema import validate_document
from memory_bench_platform.flywheel.snapshot import (
    build_snapshot,
    write_snapshot,
    workload_key,
    recompute_primary,
)


@pytest.mark.parametrize("status", ["ok", "failed"])
def test_native_plugin_finalize_preserves_attempt_timing(tmp_path, monkeypatch, status):
    from datetime import datetime, timezone
    from memory_bench_platform.cli import main
    from memory_bench_platform.protocol import (
        JudgeResult,
        MemoryPluginTaskOutput,
        StepResultRecord,
    )
    from test_run_failure_archiving import _patch_common, _scenario, _run_args

    monkeypatch.chdir(tmp_path)
    _patch_common(monkeypatch, _scenario())

    def execute(**kwargs):
        stamp = datetime(2026, 12, 1, tzinfo=timezone.utc)
        results = [
            StepResultRecord(
                step_result_id=step.step_id + "-attempt-1",
                step_id=step.step_id,
                attempt=1,
                status="passed",
                duration_ms=1,
                started_at=stamp,
                ended_at=stamp,
                gate_passed=True,
                structured_output={"agent_answer": "tea"},
            )
            for step in kwargs["steps"]
        ]
        question = next(case for case in kwargs["cases"] if case.judge_mode != "none")
        attempts = [r.model_copy(update={"structured_output": {}}) for r in results]
        return dict(
            step_results=results,
            step_attempts=attempts,
            traces=[],
            metrics=[],
            artifacts=[],
            judge_results=[
                JudgeResult(
                    judge_id="q1",
                    run_id=kwargs["run_id"],
                    case_id=question.case_id,
                    score=1.0,
                    passed=True,
                )
            ],
        )

    monkeypatch.setattr("memory_bench_platform.cli.execute_cases", execute)
    monkeypatch.setattr(
        "memory_bench_platform.cli.run_memory_plugin_task",
        lambda *args, **kwargs: MemoryPluginTaskOutput(
            status=status,
            state="completed" if status == "ok" else "failed",
            output={"private_note": "private finalize content"},
        ),
    )
    main(_run_args("finalize-attempt-" + status, integration="agent_plugin"))
    run = tmp_path / "runs" / ("finalize-attempt-" + status)
    snapshot = build_snapshot(run)
    assert snapshot["performance"]["source"] == "step_timing"
    metric = snapshot["performance"]["metrics"]["step:memory_plugin:finalize"]
    assert metric["count"] == 1 and metric["success_rate"] == (
        1 if status == "ok" else 0
    )
    attempts = json.loads((run / "records/step_attempts.json").read_text())
    finalize = next(
        row for row in attempts if row["step_id"] == "run-memory-plugin-finalize"
    )
    assert finalize["started_at"].endswith(("Z", "+00:00"))
    assert "private finalize content" not in json.dumps(finalize)


@pytest.mark.parametrize("benchmark", ["locomo", "beam"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("raw_benchmark_score", 1.0),
        ("benchmark_score", 1.0),
        ("full_score_pass_rate", 1.0),
        ("case_passed", 2),
        ("case_failed", 0),
    ],
)
def test_summary_scores_and_outcome_counts_must_match_cases(
    tmp_path, benchmark, field, value
):
    run = native_run(tmp_path, benchmark)
    summary = json.loads((run / "reports/summary.json").read_text())
    summary[field] = value
    put(run, "reports/summary.json", summary)
    snapshot = build_snapshot(run)
    assert snapshot["validity"]["valid"] is False
    assert snapshot["quality"]["capability"] == "unknown"
    assert (
        next(e for e in snapshot["extractors"] if e["id"] == "quality")["reason"]
        == "quality_summary_mismatch"
    )


def test_binary_summary_accepts_native_four_decimal_rounding(tmp_path):
    run = native_run(tmp_path, rows=[("a", "x", 1), ("a", "x", 0), ("a", "x", 0)])
    summary = json.loads((run / "reports/summary.json").read_text())
    summary.update(raw_benchmark_score=0.3333, benchmark_score=0.3333)
    put(run, "reports/summary.json", summary)
    snapshot = build_snapshot(run)
    assert snapshot["validity"]["valid"] is True
    assert snapshot["quality"]["primary_score"] == 1 / 3


def test_continuous_summary_uses_primary_score_and_separate_pass_counts(tmp_path):
    run = native_run(
        tmp_path, "beam", [("a", "x", 1)] * 3 + [("b", "x", 0), ("a", "y", 0.5)]
    )
    summary = json.loads((run / "reports/summary.json").read_text())
    summary.update(
        raw_benchmark_score=0.5, benchmark_score=0.5, full_score_pass_rate=0.6
    )
    put(run, "reports/summary.json", summary)
    snapshot = build_snapshot(run)
    assert snapshot["validity"]["valid"] is True
    assert snapshot["quality"]["primary_score"] == 0.5


def test_invalid_run_keeps_uncensored_observed_score(tmp_path):
    run = native_run(tmp_path)
    record = json.loads((run / "run.json").read_text())
    record["status"] = "invalid"
    put(run, "run.json", record)
    summary = json.loads((run / "reports/summary.json").read_text())
    summary.update(
        status="invalid",
        raw_benchmark_score=0.5,
        benchmark_score=None,
        run_validity={"valid": False},
    )
    put(run, "reports/summary.json", summary)
    snapshot = build_snapshot(run)
    assert snapshot["quality"]["primary_score"] == 0.5
    assert (
        next(e for e in snapshot["extractors"] if e["id"] == "quality")["state"]
        == "completed"
    )


@pytest.mark.parametrize(
    "field", ["raw_benchmark_score", "benchmark_score", "case_passed", "case_failed"]
)
def test_nested_native_evaluation_cannot_contradict_case_evidence(tmp_path, field):
    run = native_run(tmp_path)
    summary = json.loads((run / "reports/summary.json").read_text())
    summary["resource_summary"]["evaluation"] = {
        field: 0 if field == "case_failed" else 1
    }
    if field == "case_passed":
        summary["resource_summary"]["evaluation"][field] = 2
    put(run, "reports/summary.json", summary)
    assert build_snapshot(run)["quality"]["capability"] == "unknown"


def test_binary_quality_is_auditable_and_private(tmp_path):
    run = native_run(tmp_path)
    snapshot = build_snapshot(run)
    validate_document(snapshot, "metric-snapshot.schema.json")
    quality = snapshot["quality"]
    assert quality["capability"] == "scored"
    assert quality["primary_score"] == recompute_primary(quality) == 0.5
    assert quality["case_total"] == quality["case_graded"] == 2
    assert quality["evaluation_coverage"] == 1
    assert len(quality["groups"]) == 2
    assert (
        quality["expected_case_set_sha256"]
        == snapshot["protocol"]["expected_case_set_sha256"]
    )
    encoded = json.dumps(snapshot)
    for secret in (
        "customer question",
        "private sample",
        "private category",
        "secret question",
        "private answer",
        "/private/",
    ):
        assert secret not in encoded


def test_beam_uses_official_group_weights_and_continuous_scores(tmp_path):
    rows = [("a", "x", 1)] * 3 + [("b", "x", 0), ("a", "y", 0.5)]
    quality = build_snapshot(native_run(tmp_path, "beam", rows))["quality"]
    assert quality["score_kind"] == "continuous"
    assert sorted(quality["cases"].values()) == [0, 0.5, 1, 1, 1]
    assert quality["primary_score"] == recompute_primary(quality) == 0.5
    assert quality["primary_score"] != sum(r[2] for r in rows) / len(rows)
    altered = deepcopy(quality)
    altered["aggregation"]["reductions"] = [{"group_by": [], "operation": "mean"}]
    assert recompute_primary(altered) is None


@pytest.mark.parametrize("mode", ["empty", "ungraded", "partial"])
def test_missing_scores_never_become_performance_only(tmp_path, mode):
    run = native_run(tmp_path)
    results = json.loads((run / "reports/case_results.json").read_text())
    if mode == "empty":
        put(run, "records/cases.json", [])
        results = []
    else:
        for row in results[: 1 if mode == "partial" else 2]:
            row.update(passed=None, score=None)
    put(run, "reports/case_results.json", results)
    quality = build_snapshot(run)["quality"]
    assert quality["capability"] != "performance_only"
    assert quality["evaluation_coverage"] != 1
    if mode != "partial":
        assert quality["primary_score"] is None


def test_profiling_precedes_steps_even_when_trace_is_invalid(tmp_path):
    run = native_run(tmp_path)
    profiling(run)
    snapshot = build_snapshot(run)
    assert snapshot["performance"]["source"] == "profiling"
    metric = snapshot["performance"]["metrics"]["recall"]
    assert metric["count"] == 2
    assert metric["success_rate"] == 0.5
    assert metric["samples_ms"] == [10, 30]
    assert metric["qps"] == 2
    assert metric["p95_ms"] == 29


def test_missing_phase_evidence_falls_back_to_terminal_step_attempts(tmp_path):
    run = native_run(tmp_path)
    put(run, "reports/profiling_analysis.json", {"overall": {"recall": {"count": 999}}})
    put(
        run,
        "records/step_results.json",
        [
            dict(step_id="s1", attempt=1, status="failed", duration_ms=30),
            dict(step_id="s1", attempt=2, status="passed", duration_ms=10),
            dict(step_id="s1", attempt=3, status="skipped", duration_ms=1000),
        ],
    )
    snapshot = build_snapshot(run)
    assert snapshot["performance"]["source"] == "step_timing"
    metric = snapshot["performance"]["metrics"]["step:memory:recall"]
    assert metric["count"] == 2 and metric["success_rate"] == 0.5
    assert metric["samples_ms"] == [30, 10]
    assert metric["qps"] is None


def test_source_hashes_move_stably_and_track_actual_inputs(tmp_path):
    run = native_run(tmp_path)
    before = write_snapshot(run)
    assert write_snapshot(run) == before
    moved = tmp_path / "moved"
    shutil.move(run, moved)
    assert build_snapshot(moved) == before
    path = "records/step_results.json"
    rows = json.loads((moved / path).read_text())
    rows[0]["duration_ms"] = 11
    put(moved, path, rows)
    after = build_snapshot(moved)
    assert after["created_from"]["files"][path] != before["created_from"]["files"][path]
    assert after["fingerprint"] == before["fingerprint"]


def test_workload_key_excludes_variants_and_includes_fixed_protocol(tmp_path):
    run = native_run(tmp_path)
    snapshot = build_snapshot(run)
    context = json.loads((run / "records/deployment_context.json").read_text())
    context["image_ids"]["memory"] = "sha256:" + "b" * 64
    put(run, "records/deployment_context.json", context)
    changed = build_snapshot(run)
    assert workload_key(snapshot["fingerprint"]["workload"]) == workload_key(
        changed["fingerprint"]["workload"]
    )
    assert snapshot["fingerprint"]["variant"] != changed["fingerprint"]["variant"]
    context["protocol"]["resource_limits"]["memory"]["cpus"] = 8
    put(run, "records/deployment_context.json", context)
    assert workload_key(build_snapshot(run)["fingerprint"]["workload"]) != workload_key(
        changed["fingerprint"]["workload"]
    )


@pytest.mark.parametrize("gap", ["planned", "model"])
def test_protocol_gaps_are_explicit(tmp_path, gap):
    run = native_run(tmp_path)
    path = "records/deployment_context.json"
    context = json.loads((run / path).read_text())
    if gap == "planned":
        context["protocol_status"] = "planned"
    else:
        context["protocol"]["models"]["memory_llm"]["status"] = "unverified"
    put(run, path, context)
    snapshot = build_snapshot(run)
    assert any(
        e["id"] == "protocol" and e["state"] == "unavailable"
        for e in snapshot["extractors"]
    )


def test_untrusted_aggregation_and_malformed_inputs_do_not_leak(tmp_path):
    run = native_run(tmp_path)
    put(run, "reports/case_results.json", {"secret": "private payload"})
    snapshot = build_snapshot(run)
    validate_document(snapshot, "metric-snapshot.schema.json")
    assert any(
        e["id"] == "quality" and e["state"] == "failed" for e in snapshot["extractors"]
    )
    assert "private payload" not in json.dumps(snapshot)


@pytest.mark.parametrize(
    "path",
    [
        "run.json",
        "reports/analysis.json",
        "reports/summary.json",
        "records/deployment_context.json",
    ],
)
def test_malformed_optional_inputs_have_stable_gaps(tmp_path, path):
    run = native_run(tmp_path)
    (run / path).write_text("{private broken input")
    snapshot = build_snapshot(run)
    validate_document(snapshot, "metric-snapshot.schema.json")
    assert any(item["state"] == "failed" for item in snapshot["extractors"])
    assert "private broken input" not in json.dumps(snapshot)


def test_full_counts_and_percentiles_survive_sample_retention(tmp_path):
    run = native_run(tmp_path)
    rows = [
        dict(
            step_id="s1",
            attempt=i,
            status="passed" if i == 10001 else "failed",
            duration_ms=i - 1,
        )
        for i in range(1, 10002)
    ]
    rows[0]["duration_ms"] = None
    put(run, "records/step_results.json", rows)
    metric = build_snapshot(run)["performance"]["metrics"]["step:memory:recall"]
    assert metric["count"] == 10001
    assert metric["success_rate"] == 1 / 10001
    assert len(metric["samples_ms"]) == 10000
    assert metric["samples_truncated"] is False
    assert metric.get("duration_count") == 10000
    rows[0]["duration_ms"] = 0
    put(run, "records/step_results.json", rows)
    metric = build_snapshot(run)["performance"]["metrics"]["step:memory:recall"]
    assert metric["count"] == 10001 and len(metric["samples_ms"]) == 10000
    assert metric["samples_truncated"] is True
    assert metric.get("duration_count") == 10001
    assert metric["p95_ms"] == 9500


def test_performance_only_needs_declared_checks_and_actual_results(tmp_path):
    run = native_run(tmp_path)
    path = "records/deployment_context.json"
    context = json.loads((run / path).read_text())
    context["protocol"]["quality"].update(
        capability="performance_only",
        primary_metric=None,
        aggregation=None,
        judge=None,
        correctness_checks=[
            dict(id="nonempty", metric="nonempty_rate", operator="gte", threshold=0.95)
        ],
    )
    put(run, path, context)
    quality = build_snapshot(run)["quality"]
    assert quality["capability"] == "performance_only"
    assert quality["correctness_checks"] == [
        dict(
            id="nonempty",
            state="unavailable",
            observed=None,
            reason="check_not_executed",
        )
    ]
    put(
        run,
        "reports/correctness_checks.json",
        [dict(id="nonempty", state="passed", observed=0.5, reason=None)],
    )
    result = build_snapshot(run)["quality"]["correctness_checks"][0]
    assert result["state"] == "failed" and result["observed"] == 0.5


def test_legacy_times_and_failure_scores_remain_explicit(tmp_path):
    run = native_run(tmp_path)
    record = json.loads((run / "run.json").read_text())
    record.update(
        status="failed",
        started_at="2026-12-01T10:00:00",
        ended_at="2026-12-01T10:00:01",
    )
    record.pop("environment")
    put(run, "run.json", record)
    snapshot = build_snapshot(run)
    assert snapshot["execution"]["started_at"] is None
    assert snapshot["execution"]["failure_kind"] == "unknown_failure"
    assert snapshot["execution"]["state_verified"] is None
    assert snapshot["validity"]["valid"] is False
    assert snapshot["quality"]["primary_score"] == 0.5


@pytest.mark.parametrize(
    "mutation", ["operation", "dimensions", "resurrection", "extra"]
)
def test_manifest_rejects_executable_or_invalid_reductions(mutation):
    from memory_bench_platform.loader import load_benchmark_skill
    from memory_bench_platform.manifests import BenchmarkManifest
    from memory_bench_platform.paths import SKILLS_ROOT
    from jsonschema import Draft202012Validator

    payload = load_benchmark_skill(SKILLS_ROOT, "beam").model_dump(exclude_none=True)
    schema = json.loads(
        (SKILLS_ROOT.parent / "schemas/benchmark-manifest.schema.json").read_text()
    )
    assert not list(Draft202012Validator(schema).iter_errors(payload))
    aggregation = payload["evaluation"]["aggregation"]
    if mutation == "operation":
        aggregation["reductions"][0]["operation"] = "eval"
    if mutation == "dimensions":
        aggregation["reductions"][0]["group_by"] = ["prompt"]
    if mutation == "resurrection":
        aggregation["reductions"] = [
            dict(group_by=[], operation="mean"),
            dict(group_by=["sample"], operation="mean"),
        ]
    if mutation == "extra":
        aggregation["handler"] = "/private/execute.py"
    with pytest.raises(ValueError):
        BenchmarkManifest.model_validate(payload)
    assert list(Draft202012Validator(schema).iter_errors(payload))


def test_native_protocol_freezes_manifest_quality_declaration(tmp_path):
    from test_deployment_context import native_protocol
    from memory_bench_platform.flywheel.snapshot import quality_declaration

    run = native_run(tmp_path)
    context = json.loads((run / "records/deployment_context.json").read_text())
    contract = json.loads((run / "records/run_contract.json").read_text())
    contract["selection"] = {"benchmark_id": "locomo"}
    frozen = native_protocol(context, run_contract=contract)
    assert frozen["quality"]["capability"] == "scored"
    assert (
        frozen["quality"]["aggregation"]
        == quality_declaration("locomo", contract["evaluation"])["aggregation"]
    )


@pytest.mark.parametrize(
    "path",
    [
        "run.json",
        "reports/analysis.json",
        "reports/summary.json",
        "records/deployment_context.json",
        "records/run_contract.json",
        "records/cases.json",
        "reports/case_results.json",
        "records/steps.json",
        "records/step_results.json",
    ],
)
def test_every_consumed_input_has_a_content_hash(tmp_path, path):
    run = native_run(tmp_path)
    before = build_snapshot(run)
    assert before["created_from"]["files"][path]
    payload = json.loads((run / path).read_text())
    # Whitespace changes input bytes without changing their meaning.
    (run / path).write_text(json.dumps(payload, indent=3))
    after = build_snapshot(run)
    assert before["created_from"]["files"][path] != after["created_from"]["files"][path]


def test_profile_sources_and_overlapping_target_windows_are_auditable(tmp_path):
    run = native_run(tmp_path)
    profiling(run)
    path = run / "phase_events.jsonl"
    phase = json.loads(path.read_text())
    phase["target_id"] = "agent"
    path.write_text(path.read_text() + json.dumps(phase) + "\n")
    registry = json.loads((run / "target_registry.json").read_text())
    registry["targets"].append(
        dict(target_id="agent", role="agent", physical_instance_id="agent-1")
    )
    put(run, "target_registry.json", registry)
    snapshot = build_snapshot(run)
    assert snapshot["performance"]["metrics"]["recall"]["count"] == 2
    for name in [
        "phase_events.jsonl",
        "target_registry.json",
        "profiling/collector_status.json",
        "profiling_client_events.jsonl",
        "reports/profiling_analysis.json",
    ]:
        assert snapshot["created_from"]["files"][name]


@pytest.mark.parametrize("field", ["config", "environment", "version_selection"])
def test_malformed_nested_run_metadata_cannot_crash_extractors(tmp_path, field):
    run = native_run(tmp_path)
    record = json.loads((run / "run.json").read_text())
    record[field] = ["private metadata"]
    put(run, "run.json", record)
    snapshot = build_snapshot(run)
    validate_document(snapshot, "metric-snapshot.schema.json")
    assert "private metadata" not in json.dumps(snapshot)


def test_variant_tracks_selected_system_versions_without_changing_workload(tmp_path):
    run = native_run(tmp_path)
    before = build_snapshot(run)
    record = json.loads((run / "run.json").read_text())
    record["version_selection"] = {
        "memory": {
            "targets": [
                dict(name="ogmemory", scope="memory_backend", selected_version="v2.0")
            ]
        }
    }
    put(run, "run.json", record)
    after = build_snapshot(run)
    assert after["fingerprint"]["variant"]["versions"]["ogmemory"] == "v2.0"
    assert after["fingerprint"]["workload"] == before["fingerprint"]["workload"]


def test_setup_cases_are_not_part_of_quality_denominator(tmp_path):
    run = native_run(tmp_path)
    path = "records/cases.json"
    cases = json.loads((run / path).read_text())
    cases.append(dict(case_id="setup", judge_mode="none"))
    put(run, path, cases)
    quality = build_snapshot(run)["quality"]
    assert quality["case_total"] == 2 and quality["evaluation_coverage"] == 1


def test_duplicate_step_definitions_cannot_silently_change_metric_identity(tmp_path):
    run = native_run(tmp_path)
    put(
        run,
        "records/steps.json",
        [
            dict(step_id="s1", operator_kind="memory", inputs={"action": action})
            for action in ["recall", "ingest"]
        ],
    )
    snapshot = build_snapshot(run)
    assert snapshot["performance"]["source"] == "unavailable"
    assert any(
        e["id"] == "step_timing" and e["state"] == "failed"
        for e in snapshot["extractors"]
    )


def test_legacy_contract_cannot_borrow_current_aggregation(tmp_path):
    run = native_run(tmp_path)
    put(
        run, "records/run_contract.json", {"evaluation": {"primary_metric": "accuracy"}}
    )
    quality = build_snapshot(run)["quality"]
    assert quality["capability"] == "unknown" and quality["primary_score"] is None


def test_beam_preserves_official_rounding_at_each_mean_reduction(tmp_path):
    from statistics import mean

    quality = build_snapshot(
        native_run(tmp_path, "beam", [("a", "x", 0.1), ("a", "x", 0.2)])
    )["quality"]
    assert quality["primary_score"] == mean([0.1, 0.2])


@pytest.mark.parametrize("benchmark", ["locomo", "beam"])
def test_actual_run_contract_carries_the_selected_aggregation(benchmark):
    from memory_bench_platform.integration import build_run_contract
    from memory_bench_platform.flywheel.snapshot import quality_declaration

    contract = build_run_contract(benchmark, "openclaw", "ogmemory")
    declaration = quality_declaration(benchmark, contract.get("evaluation", {}))
    assert declaration is not None
    assert declaration["primary_metric"] == contract["judge_runtime"]["primary_metric"]


def test_snapshot_writer_cannot_follow_reports_directory_outside_archive(tmp_path):
    run = native_run(tmp_path)
    external = tmp_path / "outside"
    shutil.move(run / "reports", external)
    (run / "reports").symlink_to(external, target_is_directory=True)
    with pytest.raises(ValueError, match="snapshot_path"):
        write_snapshot(run)
    assert not (external / "metric_snapshot.json").exists()


def test_parent_failure_invalidates_completed_native_run_without_losing_scores(
    tmp_path,
):
    run = native_run(tmp_path)
    record = json.loads((run / "run.json").read_text())
    record["environment"]["experiment_evidence"].update(
        state_verified=False,
        failure_kind="system_failure",
        reason="read_only_state_changed",
    )
    put(run, "run.json", record)
    snapshot = build_snapshot(run)
    assert snapshot["validity"]["valid"] is False
    assert snapshot["quality"]["primary_score"] == 0.5


@pytest.mark.parametrize(
    "path,key",
    [
        ("reports/analysis.json", "resource_summary"),
        ("reports/summary.json", "run_validity"),
    ],
)
def test_invalid_nested_report_fields_leave_safe_gaps(tmp_path, path, key):
    run = native_run(tmp_path)
    payload = json.loads((run / path).read_text())
    payload[key] = ["private nested field"]
    put(run, path, payload)
    snapshot = build_snapshot(run)
    validate_document(snapshot, "metric-snapshot.schema.json")
    assert "private nested field" not in json.dumps(snapshot)


def test_declared_profile_phases_do_not_shrink_when_measurements_are_missing(tmp_path):
    run = native_run(tmp_path)
    record = json.loads((run / "run.json").read_text())
    record["config"]["profiling"] = {"phases": ["ingest", "drain", "recall"]}
    put(run, "run.json", record)
    profiling(run)
    before = build_snapshot(run)
    (run / "profiling_client_events.jsonl").unlink()
    after = build_snapshot(run)
    assert before["fingerprint"]["workload"]["profiling_phases"] == [
        "drain",
        "ingest",
        "recall",
    ]
    assert before["fingerprint"] == after["fingerprint"]


@pytest.mark.parametrize("source", ["locomo", "locomo:default"])
def test_real_run_record_round_trip_retains_benchmark_identity(tmp_path, source):
    from memory_bench_platform.protocol import RunRecord

    run = native_run(tmp_path)
    record = json.loads((run / "run.json").read_text())
    record.update(source_id=source, source_kind="benchmark_scenario")
    put(run, "run.json", RunRecord(**record).model_dump(mode="json"))
    snapshot = build_snapshot(run)
    assert snapshot["fingerprint"]["workload"]["benchmark_id"] == "locomo"
    assert snapshot["quality"]["primary_score"] == 0.5


@pytest.mark.parametrize("field", ["implementation", "metric"])
def test_frozen_quality_identity_cannot_be_replaced_by_current_implementation(
    tmp_path, field
):
    from memory_bench_platform.flywheel.snapshot import quality_declaration

    run = native_run(tmp_path)
    path = "records/deployment_context.json"
    context = json.loads((run / path).read_text())
    evaluation = json.loads((run / "records/run_contract.json").read_text())[
        "evaluation"
    ]
    context["protocol"]["quality"].update(quality_declaration("locomo", evaluation))
    if field == "implementation":
        context["protocol"]["quality"]["aggregation"]["implementation_sha256"] = (
            "b" * 64
        )
    else:
        context["protocol"]["quality"]["primary_metric"] = "another_metric"
    put(run, path, context)
    snapshot = build_snapshot(run)
    assert snapshot["quality"]["capability"] == "unknown"
    assert any(
        e["id"] == "quality" and e["reason"] == "frozen_quality_mismatch"
        for e in snapshot["extractors"]
    )


def performance_only_context(run):
    path = "records/deployment_context.json"
    context = json.loads((run / path).read_text())
    context["protocol"]["quality"].update(
        capability="performance_only",
        primary_metric=None,
        aggregation=None,
        judge=None,
        correctness_checks=[
            dict(id="check", metric="nonempty", operator="gte", threshold=0.95)
        ],
    )
    put(run, path, context)
    return context


@pytest.mark.parametrize(
    "conflict", ["duplicate_declaration", "duplicate_result", "boolean", "failed"]
)
def test_correctness_checks_cannot_hide_ambiguous_or_failed_evidence(
    tmp_path, conflict
):
    run = native_run(tmp_path)
    context = performance_only_context(run)
    result = dict(id="check", state="passed", observed=0.975, reason=None)
    results = [result]
    if conflict == "duplicate_declaration":
        context["protocol"]["quality"]["correctness_checks"].append(
            dict(id="check", metric="nonempty", operator="gte", threshold=0.9999)
        )
    if conflict == "duplicate_result":
        results.append(dict(result, state="failed", observed=0.5))
    if conflict == "boolean":
        result["observed"] = True
    if conflict == "failed":
        result.update(state="failed", observed=0.975)
    put(run, "records/deployment_context.json", context)
    put(run, "reports/correctness_checks.json", results)
    snapshot = build_snapshot(run)
    assert not any(
        c["state"] == "passed" for c in snapshot["quality"]["correctness_checks"]
    )


@pytest.mark.parametrize("problem", ["missing", "post", "expected", "prepared"])
def test_state_verification_requires_complete_consistent_evidence(tmp_path, problem):
    run = native_run(tmp_path)
    record = json.loads((run / "run.json").read_text())
    context = json.loads((run / "records/deployment_context.json").read_text())
    context["protocol"]["state"]["policy"] = "read_only_seeded"
    evidence = record["environment"]["experiment_evidence"]
    if problem == "missing":
        record["environment"]["experiment_evidence"] = {"state_verified": True}
    if problem == "post":
        evidence["post_state_digest"] = "b" * 64
    if problem == "expected":
        context["protocol"]["state"]["expected_digest"] = "b" * 64
    if problem == "prepared":
        context["preparation_result"]["state_digest"] = "b" * 64
    put(run, "run.json", record)
    put(run, "records/deployment_context.json", context)
    snapshot = build_snapshot(run)
    assert snapshot["execution"]["state_verified"] is not True


def test_performance_only_does_not_require_a_judge(tmp_path):
    run = native_run(tmp_path)
    performance_only_context(run)
    snapshot = build_snapshot(run)
    assert (
        next(e for e in snapshot["extractors"] if e["id"] == "protocol")["state"]
        == "completed"
    )


@pytest.mark.parametrize(
    "conflict", ["run_id", "case_total", "case_ungraded", "primary_metric"]
)
def test_summary_conflicts_cannot_claim_complete_scoring(tmp_path, conflict):
    run = native_run(tmp_path)
    summary = json.loads((run / "reports/summary.json").read_text())
    summary[conflict] = {
        "run_id": "another-run",
        "case_total": 3,
        "case_ungraded": 1,
        "primary_metric": "another_metric",
    }[conflict]
    put(run, "reports/summary.json", summary)
    snapshot = build_snapshot(run)
    assert snapshot["validity"]["valid"] is False
    assert snapshot["quality"]["capability"] == "unknown"


def test_absent_case_artifacts_are_unknown_instead_of_known_zero(tmp_path):
    run = native_run(tmp_path)
    (run / "records/cases.json").unlink()
    (run / "reports/case_results.json").unlink()
    quality = build_snapshot(run)["quality"]
    assert quality["case_total"] is None and quality["case_graded"] is None


def test_cpu_utilization_comes_from_existing_idle_summary(tmp_path):
    run = native_run(tmp_path)
    put(run, "reports/analysis.json", {"resource_summary": {"cpu_idle_avg": 85.0}})
    assert build_snapshot(run)["resources"]["cpu_mean_pct"] == 15


def test_utc_conversion_overflow_is_a_missing_timestamp(tmp_path):
    run = native_run(tmp_path)
    record = json.loads((run / "run.json").read_text())
    record["started_at"] = "0001-01-01T00:00:00+01:00"
    put(run, "run.json", record)
    assert build_snapshot(run)["execution"]["started_at"] is None


def test_legacy_missing_retry_attempts_are_explicitly_unavailable(tmp_path):
    run = native_run(tmp_path)
    put(
        run,
        "records/step_results.json",
        [dict(step_id="s1", attempt=2, status="passed", duration_ms=10)],
    )
    assert build_snapshot(run)["performance"]["source"] == "unavailable"


def test_separate_attempt_archive_preserves_failures_without_changing_final_results(
    tmp_path,
):
    run = native_run(tmp_path)
    rows = [
        dict(step_id="s1", attempt=1, status="failed", duration_ms=30),
        dict(step_id="s1", attempt=2, status="passed", duration_ms=10),
    ]
    put(run, "records/step_results.json", rows[-1:])
    put(run, "records/step_attempts.json", rows)
    snapshot = build_snapshot(run)
    metric = snapshot["performance"]["metrics"]["step:memory:recall"]
    assert metric["count"] == 2 and metric["success_rate"] == 0.5
    assert metric["samples_ms"] == [30, 10]
    assert snapshot["created_from"]["files"]["records/step_attempts.json"]


def replay_events(run):
    put(
        run,
        "external_artifacts/replay/run_config.json",
        {"schema": "production-replay-config/1", "run_id": "run-1"},
    )
    path = run / "external_artifacts/replay/request_events.jsonl"
    path.write_text(
        json.dumps(
            dict(
                request_id="r1",
                operation="search",
                ts="2026-12-01T10:00:00.200Z",
                duration_ms=100,
                status="ok",
                state="completed",
            )
        )
        + "\n"
    )


def test_supported_replay_profiling_tracks_the_actual_event_inputs(tmp_path):
    run = native_run(tmp_path)
    profiling(run)
    (run / "profiling_client_events.jsonl").unlink()
    replay_events(run)
    snapshot = build_snapshot(run)
    assert snapshot["performance"]["source"] == "profiling"
    assert snapshot["performance"]["metrics"]["recall"]["samples_ms"] == [100]
    for name in [
        "external_artifacts/replay/run_config.json",
        "external_artifacts/replay/request_events.jsonl",
    ]:
        assert snapshot["created_from"]["files"][name]


def test_ambiguous_profiling_inputs_are_not_silently_selected(tmp_path):
    run = native_run(tmp_path)
    profiling(run)
    replay_events(run)
    snapshot = build_snapshot(run)
    assert snapshot["performance"]["source"] != "profiling"
    assert (
        next(e for e in snapshot["extractors"] if e["id"] == "profiling")["reason"]
        == "ambiguous_client_events"
    )


def test_legacy_profile_retry_summary_cannot_hide_failed_attempts(tmp_path):
    run = native_run(tmp_path)
    profiling(run)
    rows = [
        dict(step_id="s1", attempt=1, status="failed", duration_ms=30),
        dict(step_id="s1", attempt=2, status="passed", duration_ms=10),
    ]
    put(run, "records/step_results.json", rows[-1:])
    put(run, "records/step_attempts.json", rows)
    snapshot = build_snapshot(run)
    assert snapshot["performance"]["source"] == "step_timing"
    assert snapshot["performance"]["metrics"]["step:memory:recall"]["count"] == 2


def test_unrecognized_benchmark_field_cannot_replace_missing_native_identity(tmp_path):
    run = native_run(tmp_path)
    record = json.loads((run / "run.json").read_text())
    record.pop("source_id")
    record["benchmark_id"] = "locomo"
    put(run, "run.json", record)
    snapshot = build_snapshot(run)
    assert snapshot["fingerprint"]["workload"]["benchmark_id"] is None


def test_performance_only_cannot_use_summary_from_another_run(tmp_path):
    run = native_run(tmp_path)
    performance_only_context(run)
    put(run, "reports/summary.json", dict(run_id="another-run", status="passed"))
    assert build_snapshot(run)["validity"]["valid"] is False


def test_profiling_archives_valid_duration_count_before_sampling(tmp_path):
    run = native_run(tmp_path)
    profiling(run)
    metric = build_snapshot(run)["performance"]["metrics"]["recall"]
    assert metric["count"] == 2 and metric["success_rate"] == 0.5
    assert metric.get("duration_count") == 2
