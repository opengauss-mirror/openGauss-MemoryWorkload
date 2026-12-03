"""Archive contracts reject accidental payload fields before they reach disk."""
from __future__ import annotations

from copy import deepcopy
from importlib import import_module, resources
import json

import pytest
from jsonschema import Draft202012Validator


SHA = "a" * 64
STAMP = "2026-12-02T10:00:00Z"
NAMES = ("deployment-context", "metric-snapshot", "compare-result", "findings", "baseline")


def _api():
    # Import inside each test so the initial RED run reports missing behavior.
    try:
        return import_module("memory_bench_platform.flywheel.schema")
    except ModuleNotFoundError:
        pytest.fail("Task 1 archive schema helpers are not implemented")


def _hardware():
    return {"profile": "arm-test", "facts": {"cpu_model": "test-cpu", "logical_cpus": 8,
            "memory_gib": 32, "arch": "aarch64", "os": "Linux"}}


def _execution_limits():
    return {"qa_concurrency": 1, "judge_concurrency": 1, "sample_concurrency": 1}


def _aggregation():
    return {"id": "accuracy", "version": "1", "implementation_sha256": SHA,
            "reductions": [{"group_by": [], "operation": "mean"}]}


def _model():
    return {"provider_class": "local", "model_id": "test-model", "revision": None,
            "settings_sha256": SHA, "status": "verified"}


def _protocol():
    return {"entrypoint": "native", "expected_case_set_sha256": SHA,
            "benchmark_implementation_sha256": SHA, "execution": _execution_limits(),
            "quality": {"capability": "scored", "primary_metric": "accuracy",
                        "aggregation": _aggregation(), "correctness_checks": [], "judge": _model(),
                        "prompt_sha256": SHA, "settings_sha256": SHA},
            "models": {"memory_llm": _model()},
            "resource_limits": {"memory": {"cpus": 4, "memory_mb": 4096, "numa_node": None}},
            "measurement": {"source_policy": "auto", "configuration_sha256": SHA,
                            "timing_contract_version": "attempt/1", "extractor_version": "snapshot/1",
                            "warmup_sha256": SHA, "retry_sha256": SHA, "timeout_sha256": SHA},
            "state": {"policy": "reset_each_run", "preparation_sha256": SHA, "expected_digest": SHA},
            "optimization_target": ["memory"], "controls_status": "verified"}


def _topology():
    return {"agent": "openclaw", "memory": "ogmemory", "agent_replicas": 1,
            "gateway_pool": None, "vector": None, "graph": None, "mock": None}


def _variant():
    return {"versions": {"memory": "1.0"}, "image_ids": {"memory": "sha256:" + SHA},
            "deployment_config_sha256": SHA, "config_hashes": {"memory/config": SHA}}


def _workload():
    return {"benchmark_id": "locomo", "benchmark_version": "1.0", "dataset_sha256": SHA,
            "hardware_profile": "arm-test", "model_mode": "real-model",
            "memory_integration": "backend_direct", "execution": _execution_limits(),
            "topology": _topology(), "profiling_phases": ["recall"], "protocol_sha256": SHA}


def _metric():
    return {"count": 2, "success_rate": 1.0, "qps": None, "p50_ms": 10, "p95_ms": 10,
            "p99_ms": 10, "samples_ms": [10, 10], "samples_truncated": False}


def _snapshot(run_id="run-1"):
    return {"schema": "metric-snapshot/1", "run_id": run_id,
            "created_from": {"extractor_version": "snapshot/1", "files": {"run.json": SHA,
                             "reports/analysis.json": SHA, "reports/profiling_analysis.json": None}},
            "fingerprint": {"workload": _workload(), "variant": _variant()},
            "protocol": _protocol(), "hardware": _hardware(),
            "execution": {"started_at": STAMP, "ended_at": STAMP, "failure_kind": None,
                          "state_verified": True, "declared_policy_sha256": SHA},
            "validity": {"valid": True, "excluded_reason": None},
            "quality": {"capability": "scored", "primary_metric": "accuracy", "score_kind": "binary",
                        "primary_score": 1.0, "case_total": 2, "case_graded": 2,
                        "evaluation_coverage": 1.0, "expected_case_set_sha256": SHA,
                        "aggregation": _aggregation(), "correctness_checks": [], "cases": {"case-1": 1, "case-2": 1},
                        "groups": {"case-1": {"sample": "sample-1", "category": "category-1"}}},
            "performance": {"source": "step_timing", "metrics": {"step:memory:recall": _metric()}},
            "resources": {"cpu_mean_pct": None, "mem_used_peak_mb": None},
            "extractors": [{"id": "quality", "state": "completed", "reason": None}]}


def _policy():
    return {"quality_margin": .01, "alpha": .05, "min_coverage": .95, "min_effect": .05,
            "guardrail_margin": .05, "min_request_success": .99, "max_success_drop": .01,
            "max_system_failure_rate": 0.0, "min_runs": 3, "bootstrap_iterations": 2000,
            "required_metrics": ["step:memory:recall.p95_ms"],
            "primary_metrics": ["step:memory:recall.p95_ms"]}


def _attempt(run_id="run-1"):
    return {"run_id": run_id, "round": 1, "combination": "combo", "status": "completed",
            "failure_kind": None, "reason": None, "started_at": STAMP, "ended_at": STAMP,
            "preparation": {"state_verified": True, "state_digest": SHA}}


def _quality_gate():
    return {"state": "passed", "baseline_mean": 1.0, "candidate_mean": 1.0,
            "delta_quality": 0.0, "lower_bound": 0.0, "upper_bound": 0.0, "margin": .01,
            "method": "run-bootstrap/1", "degenerate": True, "paired_count": 2}


def _summary():
    return {"planned": 3, "attempted": 3, "completed": 3,
            "system_failures": 0, "harness_failures": 0, "unknown_failures": 0}


def _comparison():
    estimate = {"baseline": 10, "candidate": 8, "delta_rel": -.2, "ci95": [-.2, -.2]}
    rate = {"baseline": 1.0, "candidate": 1.0, "delta": 0.0}
    group = {"workload": _workload(), "comparison_policy": _policy(), "policy_sha256": SHA,
             "baseline_key": "locomo-" + "a" * 16, "variant_diff": [], "quality_gate": _quality_gate(),
             "reliability_gate": {"state": "passed", "baseline": _summary(),
                                  "candidate": _summary(), "reasons": []},
             "required_gate": {"state": "passed", "missing_metrics": []},
             "metrics": {"step:memory:recall": {"p50_ms": deepcopy(estimate), "p95_ms": estimate,
                         "success_rate": rate, "qps": {"baseline": None, "candidate": None, "delta": None},
                         "verdict": "improved", "guardrail": "passed"}},
             "attempts": {"baseline": [_attempt("base-1")], "candidate": [_attempt()]},
             "excluded_runs": [], "policy_predeclared": True, "verdict": "improved",
             "strength": "replicated", "lookup_status": "found", "reasons": [],
             "seeds": {"quality": 42, "performance": {"step:memory:recall": 43}}}
    return {"schema": "compare-result/1", "compare_id": "compare-1", "role": "discovery",
            "started_at": STAMP, "completed_at": STAMP, "confirmation_of": None,
            "comparison_policy": _policy(), "policy_sha256": SHA,
            "inputs": {"baseline_registry": {"locomo-" + "a" * 16: {"path": "inputs/baseline_registry/locomo.json", "sha256": SHA}}, "evidence": [],
                       "baseline": [{"run_id": "base-1", "path": "inputs/baseline/1.json", "snapshot_sha256": SHA}],
                       "candidate": [{"run_id": "run-1", "path": "inputs/candidate/1.json", "snapshot_sha256": SHA}]},
            "method_versions": {"snapshot": "snapshot/1", "quality": "run-bootstrap/1",
                                "latency": "hierarchical-bootstrap/1", "platform": "0.1.0"},
            "combinations": {"combo": group}, "total_verdict": "improved"}


def _documents():
    context = {"schema": "deployment-context/1", "deployment": "test", "combination": "combo",
               "memory_instance": "memory", "deployment_config_sha256": SHA,
               "config_hashes": {"memory/config": SHA}, "image_ids": {"memory": "sha256:" + SHA},
               "topology": _topology(), "execution": _execution_limits(), "dataset_sha256": SHA,
               "hardware": _hardware(),
               "model_mode": "real-model", "protocol_status": "frozen", "protocol": _protocol(),
               "preparation_result": {"state_verified": True, "state_digest": SHA, "round": 1},
               "declared_policy_sha256": SHA}
    findings = {"schema": "findings/1", "scope": "run", "role": None,
                "source": {"run_ids": ["run-1"], "compare_id": None},
                "findings": [{"id": "0" * 16, "kind": "data_gap",
                              "subject": {"combination": "combo", "target": "memory", "phase": "recall",
                                          "stage": None, "metric": "p95_ms"},
                              "observation": {"baseline": None, "candidate": None, "delta_rel": None,
                                              "ci95": None, "unit": "ms"},
                              "evidence": [{"path": "reports/metric_snapshot.json", "pointer": "/extractors/0"}],
                              "confidence": "inconclusive", "next_experiment": "补齐证据后复跑",
                              "suggested_change": None}]}
    current = {"snapshots": [_snapshot(f"run-{n}") for n in range(1, 4)],
               "attempts": [_attempt(f"run-{n}") for n in range(1, 4)], "variant": _variant(),
               "promoted_by": "unknown", "promoted_at": STAMP, "reason": "Initial reference",
               "promotion_kind": "initialization", "forced": True, "compare": None,
               "source_run_ids": ["run-1", "run-2", "run-3"]}
    baseline = {"schema": "baseline/1", "key": "locomo-" + "a" * 16, "workload": _workload(),
                "comparison_policy": _policy(), "policy_sha256": SHA, "current": current, "history": []}
    return dict(zip(NAMES, [context, _snapshot(), _comparison(), findings, baseline]))


def _history_entry(baseline):
    entry = deepcopy(baseline["current"])
    entry["comparison_policy"] = deepcopy(baseline["comparison_policy"])
    entry["policy_sha256"] = baseline["policy_sha256"]
    for snapshot in entry["snapshots"]:
        for metric in snapshot["performance"]["metrics"].values():
            metric.pop("samples_ms")
    return entry


@pytest.mark.parametrize("name", NAMES)
def test_all_five_minimal_documents_validate(name):
    api = _api()
    payload = _documents()[name]
    before = deepcopy(payload)
    assert api.validate_document(payload, name + ".schema.json") is None
    assert payload == before


@pytest.mark.parametrize("name", NAMES)
def test_packaged_schemas_are_valid(name):
    api = _api()
    schema = json.loads(resources.files("schemas").joinpath(name + ".schema.json").read_text())
    Draft202012Validator.check_schema(schema)


@pytest.mark.parametrize("name,location", [
    ("deployment-context", ("hardware", "facts")),
    ("deployment-context", ("protocol", "models", "memory_llm")),
    ("metric-snapshot", ("quality",)),
    ("metric-snapshot", ("performance", "metrics", "step:memory:recall")),
    ("compare-result", ("combinations", "combo", "quality_gate")),
    ("compare-result", ("combinations", "combo", "attempts", "candidate", 0)),
    ("findings", ("findings", 0, "subject")),
    ("baseline", ("current", "snapshots", 0, "quality")),
])
def test_nested_business_field_rejected(name, location):
    api = _api()
    payload = _documents()[name]
    target = payload
    for key in location:
        target = target[key]
    target["question"] = "PRIVATE_QUESTION_MUST_NOT_BE_ECHOED"
    with pytest.raises(ValueError, match="^invalid_document$") as exc:
        api.validate_document(payload, name + ".schema.json")
    assert "PRIVATE_QUESTION" not in str(exc.value)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_nan_and_inf_rejected(value, tmp_path):
    api = _api()
    payload = _snapshot()
    payload["performance"]["metrics"]["step:memory:recall"]["samples_ms"] = [value]
    with pytest.raises(ValueError, match="^invalid_json_value$"):
        api.canonical_json(payload)
    with pytest.raises(ValueError):
        api.validate_document(payload, "metric-snapshot.schema.json")
    with pytest.raises(ValueError):
        api.write_document(tmp_path / "new" / "snapshot.json", payload, "metric-snapshot.schema.json")
    assert not (tmp_path / "new").exists()


def test_field_order_does_not_change_hash():
    api = _api()
    assert api.canonical_json({"b": 2, "a": 1}) == '{"a":1,"b":2}'
    assert api.sha256_json({"b": 2, "a": 1}) == api.sha256_json({"a": 1, "b": 2})
    assert api.sha256_json({"a": 1, "b": 2}) == "43258cff783fe7036d8a43033f830adfc60ec037382473548ac742b888292777"
    assert api.canonical_json({"结论": "缺失"}) == '{"结论":"缺失"}'


@pytest.mark.parametrize("value", [{1: "value"}, {"nested": {None: 1}}, {"bad": object()}, "\ud800"])
def test_non_json_values_rejected_without_content(value):
    api = _api()
    with pytest.raises(ValueError, match="^invalid_json_value$"):
        api.canonical_json(value)


@pytest.mark.parametrize("name", ["../trace-manifest.schema.json", "trace-manifest.schema.json", "https://private.invalid/schema"])
def test_unknown_schema_name_rejected(name):
    api = _api()
    with pytest.raises(ValueError, match="^unknown_schema$"):
        api.validate_document({}, name)


def test_write_validates_before_replacing_existing_file(tmp_path):
    api = _api()
    target = tmp_path / "snapshot.json"
    target.write_text("existing")
    payload = _snapshot()
    payload["question"] = "private"
    with pytest.raises(ValueError):
        api.write_document(target, payload, "metric-snapshot.schema.json")
    assert target.read_text() == "existing"
    api.write_document(target, _snapshot(), "metric-snapshot.schema.json")
    assert json.loads(target.read_text()) == _snapshot()


@pytest.mark.parametrize("gate", ["passed", "regressed", "inconclusive", "not_applicable"])
def test_quality_gate_states(gate):
    api = _api()
    payload = _comparison()
    payload["combinations"]["combo"]["quality_gate"]["state"] = gate
    api.validate_document(payload, "compare-result.schema.json")


@pytest.mark.parametrize("verdict", ["improved", "regressed", "mixed", "inconclusive", "quality_regression", "incomparable", "invalid"])
def test_comparison_verdicts(verdict):
    api = _api()
    payload = _comparison()
    payload["total_verdict"] = verdict
    payload["combinations"]["combo"]["verdict"] = verdict
    api.validate_document(payload, "compare-result.schema.json")


@pytest.mark.parametrize("strength", ["indicative", "moderate", "replicated"])
def test_evidence_strengths(strength):
    api = _api()
    payload = _comparison()
    payload["combinations"]["combo"]["strength"] = strength
    api.validate_document(payload, "compare-result.schema.json")


@pytest.mark.parametrize("kind", ["harness_failure", "system_failure", "unknown_failure"])
def test_failure_kinds_preserved_in_attempts(kind):
    api = _api()
    payload = _comparison()
    attempt = payload["combinations"]["combo"]["attempts"]["candidate"][0]
    attempt.update(status="failed", failure_kind=kind, reason="operation_failed")
    api.validate_document(payload, "compare-result.schema.json")


def test_confirmation_reference_required():
    api = _api()
    payload = _comparison()
    payload["role"] = "confirmation"
    with pytest.raises(ValueError):
        api.validate_document(payload, "compare-result.schema.json")
    payload["confirmation_of"] = {"compare_id": "discovery-1", "sha256": SHA,
                                  "path": "inputs/discovery.json", "completed_at": STAMP}
    api.validate_document(payload, "compare-result.schema.json")


def test_no_baseline_is_lookup_status_not_verdict():
    api = _api()
    payload = _comparison()
    group = payload["combinations"]["combo"]
    group.update(lookup_status="no_baseline", verdict="inconclusive")
    payload["total_verdict"] = "inconclusive"
    api.validate_document(payload, "compare-result.schema.json")
    group["verdict"] = "no_baseline"
    with pytest.raises(ValueError):
        api.validate_document(payload, "compare-result.schema.json")


def test_history_requires_samples_to_be_removed():
    api = _api()
    payload = _documents()["baseline"]
    old = deepcopy(payload["current"])
    old["comparison_policy"] = deepcopy(payload["comparison_policy"])
    old["policy_sha256"] = payload["policy_sha256"]
    payload["history"] = [old]
    with pytest.raises(ValueError):
        api.validate_document(payload, "baseline.schema.json")
    for snapshot in old["snapshots"]:
        for metric in snapshot["performance"]["metrics"].values():
            metric.pop("samples_ms")
    api.validate_document(payload, "baseline.schema.json")
    payload["current"]["snapshots"][0]["performance"]["metrics"]["step:memory:recall"].pop("samples_ms")
    with pytest.raises(ValueError):
        api.validate_document(payload, "baseline.schema.json")


def test_history_retains_policy_before_reset():
    api = _api()
    payload = _documents()["baseline"]
    payload["history"] = [_history_entry(payload)]
    payload["comparison_policy"]["quality_margin"] = .02
    payload["policy_sha256"] = "b" * 64
    payload["current"].update(promotion_kind="reset", reason="Change quality margin")
    api.validate_document(payload, "baseline.schema.json")


@pytest.mark.parametrize("field", ["comparison_policy", "policy_sha256"])
def test_history_requires_own_policy(field):
    api = _api()
    payload = _documents()["baseline"]
    payload["history"] = [_history_entry(payload)]
    api.validate_document(payload, "baseline.schema.json")
    payload["history"][0].pop(field)
    with pytest.raises(ValueError, match="^invalid_document$"):
        api.validate_document(payload, "baseline.schema.json")


def test_history_without_policy_cannot_inherit_current_policy():
    api = _api()
    payload = _documents()["baseline"]
    entry = _history_entry(payload)
    entry.pop("comparison_policy")
    entry.pop("policy_sha256")
    payload["history"] = [entry]
    with pytest.raises(ValueError, match="^invalid_document$"):
        api.validate_document(payload, "baseline.schema.json")


@pytest.mark.parametrize("location", ["current", "history"])
@pytest.mark.parametrize("verdict", ["improved", "regressed", "mixed", "inconclusive",
                                    "quality_regression", "incomparable", "invalid"])
def test_confirmed_promotion_requires_improved_verdict(location, verdict):
    api = _api()
    payload = _documents()["baseline"]
    if location == "current":
        entry = payload["current"]
    else:
        entry = _history_entry(payload)
        payload["history"] = [entry]
    entry.update(promotion_kind="confirmed_improvement", forced=False,
                 compare={"compare_id": "confirmation-1", "discovery_compare_id": "discovery-1",
                          "verdict": "improved", "strength": "replicated"})
    api.validate_document(payload, "baseline.schema.json")
    entry["compare"]["verdict"] = verdict
    if verdict == "improved":
        api.validate_document(payload, "baseline.schema.json")
    else:
        with pytest.raises(ValueError, match="^invalid_document$"):
            api.validate_document(payload, "baseline.schema.json")


@pytest.mark.parametrize("location", ["current", "history"])
@pytest.mark.parametrize("strength", ["indicative", "moderate", "replicated"])
def test_confirmed_promotion_requires_replicated_evidence(location, strength):
    api = _api()
    payload = _documents()["baseline"]
    if location == "current":
        entry = payload["current"]
    else:
        entry = _history_entry(payload)
        payload["history"] = [entry]
    entry.update(promotion_kind="confirmed_improvement", forced=False,
                 compare={"compare_id": "confirmation-1", "discovery_compare_id": "discovery-1",
                          "verdict": "improved", "strength": "replicated"})
    api.validate_document(payload, "baseline.schema.json")
    entry["compare"]["strength"] = strength
    if strength == "replicated":
        api.validate_document(payload, "baseline.schema.json")
    else:
        with pytest.raises(ValueError, match="^invalid_document$"):
            api.validate_document(payload, "baseline.schema.json")


@pytest.mark.parametrize("field,value", [("min_runs", 1), ("quality_margin", -.01), ("alpha", .5),
                                        ("min_request_success", 1.1), ("required_metrics", ["agent.p95_ms"])])
def test_invalid_policy_values_rejected(field, value):
    api = _api()
    payload = _comparison()
    payload["comparison_policy"][field] = value
    with pytest.raises(ValueError):
        api.validate_document(payload, "compare-result.schema.json")


@pytest.mark.parametrize("path", ["/private/run.json", "C:/private/run.json", "https://private.invalid/run.json", "a\\run.json"])
def test_absolute_paths_and_endpoints_rejected(path):
    api = _api()
    payload = _comparison()
    payload["inputs"]["candidate"][0]["path"] = path
    with pytest.raises(ValueError):
        api.validate_document(payload, "compare-result.schema.json")


def test_missing_metrics_stay_null_and_nested_values_are_typed():
    api = _api()
    payload = _snapshot()
    metric = payload["performance"]["metrics"]["step:memory:recall"]
    metric.update(count=0, success_rate=None, p50_ms=None, p95_ms=None, p99_ms=None, samples_ms=[])
    api.validate_document(payload, "metric-snapshot.schema.json")
    metric["samples_ms"] = ["private answer"]
    with pytest.raises(ValueError):
        api.validate_document(payload, "metric-snapshot.schema.json")


@pytest.mark.parametrize("target", ["created_from", "quality", "performance", "resources"])
def test_required_snapshot_sections_cannot_disappear(target):
    api = _api()
    payload = _snapshot()
    payload.pop(target)
    with pytest.raises(ValueError):
        api.validate_document(payload, "metric-snapshot.schema.json")


@pytest.mark.parametrize("stamp", ["not-a-dateZ", "2026-02-31T10:00:00Z", "2026-12-02T10:00:00",
                                  "2026-12-02 10:00:00Z", "2026-12-02T10:00:00+08:00"])
def test_execution_timestamps_must_be_valid_utc(stamp):
    api = _api()
    payload = _snapshot()
    payload["execution"]["started_at"] = stamp
    with pytest.raises(ValueError):
        api.validate_document(payload, "metric-snapshot.schema.json")


def test_planned_context_can_be_incomplete_but_frozen_context_cannot():
    api = _api()
    payload = _documents()["deployment-context"]
    payload.update(protocol_status="planned", protocol=None)
    api.validate_document(payload, "deployment-context.schema.json")
    payload["protocol_status"] = "frozen"
    with pytest.raises(ValueError):
        api.validate_document(payload, "deployment-context.schema.json")


def test_binary_scores_are_not_continuous_scores():
    api = _api()
    payload = _snapshot()
    payload["quality"]["cases"]["case-1"] = .5
    with pytest.raises(ValueError):
        api.validate_document(payload, "metric-snapshot.schema.json")
    payload["quality"]["score_kind"] = "continuous"
    api.validate_document(payload, "metric-snapshot.schema.json")


@pytest.mark.parametrize("samples", [[-1], ["NaN"], [0] * 10001])
def test_invalid_duration_samples_rejected(samples):
    api = _api()
    payload = _snapshot()
    payload["performance"]["metrics"]["step:memory:recall"]["samples_ms"] = samples
    with pytest.raises(ValueError):
        api.validate_document(payload, "metric-snapshot.schema.json")


def test_old_significant_label_is_not_a_repeated_evidence_grade():
    api = _api()
    payload = _comparison()
    payload["combinations"]["combo"]["strength"] = "significant"
    with pytest.raises(ValueError):
        api.validate_document(payload, "compare-result.schema.json")


def test_write_creates_parent_and_preserves_utf8(tmp_path):
    api = _api()
    payload = _documents()["findings"]
    target = tmp_path / "reports" / "findings.json"
    api.write_document(target, payload, "findings.schema.json")
    assert "补齐证据后复跑" in target.read_text(encoding="utf-8")
    assert json.loads(target.read_text(encoding="utf-8")) == payload


@pytest.mark.parametrize("path", ["../run.json", "inputs/../../run.json", "..", "inputs/.."])
def test_archive_references_cannot_leave_the_archive(path):
    api = _api()
    payload = _documents()["findings"]
    api.validate_document(payload, "findings.schema.json")
    payload["findings"][0]["evidence"][0]["path"] = path
    with pytest.raises(ValueError):
        api.validate_document(payload, "findings.schema.json")


def test_performance_only_correctness_checks_are_archived():
    api = _api()
    payload = _snapshot()
    payload["protocol"]["quality"]["capability"] = "performance_only"
    payload["protocol"]["quality"].update(primary_metric=None, aggregation=None, judge=None,
                                          prompt_sha256=None, settings_sha256=None)
    payload["protocol"]["quality"]["correctness_checks"] = [
        {"id": "non_empty", "metric": "non_empty_rate", "operator": "gte", "threshold": 1}]
    payload["quality"].update(capability="performance_only", score_kind=None, primary_score=None,
                              primary_metric=None, aggregation=None, case_total=None, case_graded=None,
                              evaluation_coverage=None, expected_case_set_sha256=None, cases={}, groups={},
                              correctness_checks=[{"id": "non_empty", "state": "passed",
                                                   "observed": 1, "reason": None}])
    api.validate_document(payload, "metric-snapshot.schema.json")
    payload["quality"]["correctness_checks"][0].update(state="unavailable", observed=None,
                                                        reason="collector_unavailable")
    api.validate_document(payload, "metric-snapshot.schema.json")
    payload["quality"]["correctness_checks"][0]["raw_response"] = "PRIVATE"
    with pytest.raises(ValueError):
        api.validate_document(payload, "metric-snapshot.schema.json")


def test_multiple_combinations_keep_separate_baseline_policies_and_hashes():
    api = _api()
    payload = _comparison()
    payload.update(comparison_policy=None, policy_sha256=None)
    second = deepcopy(payload["combinations"]["combo"])
    second["comparison_policy"]["quality_margin"] = .02
    second["policy_sha256"] = "b" * 64
    second["workload"]["benchmark_id"] = "beam"
    second["baseline_key"] = "beam-" + "b" * 16
    payload["combinations"]["second"] = second
    payload["inputs"]["baseline_registry"][second["baseline_key"]] = {
        "path": "inputs/baseline_registry/beam.json", "sha256": "b" * 64}
    payload["inputs"]["evidence"] = [{"path": "inputs/evidence/run-1-findings.json", "sha256": SHA}]
    api.validate_document(payload, "compare-result.schema.json")
    payload["inputs"]["baseline_registry"][second["baseline_key"]]["raw_config"] = "PRIVATE"
    with pytest.raises(ValueError):
        api.validate_document(payload, "compare-result.schema.json")


@pytest.mark.parametrize("path", ["/Users/private/model", "C:/models/model", "C:\\models\\model", "\\\\host\\model"])
@pytest.mark.parametrize("field", ["model_id", "revision"])
def test_model_identity_excludes_absolute_paths(field, path):
    api = _api()
    payload = _snapshot()
    api.validate_document(payload, "metric-snapshot.schema.json")
    payload["protocol"]["models"]["memory_llm"][field] = path
    with pytest.raises(ValueError):
        api.validate_document(payload, "metric-snapshot.schema.json")


def test_namespaced_model_identity_is_preserved():
    api = _api()
    payload = _snapshot()
    payload["protocol"]["models"]["memory_llm"]["model_id"] = "organization/model-name"
    api.validate_document(payload, "metric-snapshot.schema.json")


@pytest.mark.parametrize("field,value", [("baseline", 1.1), ("candidate", -0.1), ("delta", 2), ("delta", -2)])
def test_comparison_success_rate_is_a_ratio(field, value):
    api = _api()
    payload = _comparison()
    api.validate_document(payload, "compare-result.schema.json")
    payload["combinations"]["combo"]["metrics"]["step:memory:recall"]["success_rate"][field] = value
    with pytest.raises(ValueError):
        api.validate_document(payload, "compare-result.schema.json")


def test_definition_validation_uses_offline_contract_without_echoing_values():
    from memory_bench_platform.flywheel.schema import validate_definition
    validate_definition(_policy(), 'compare-result.schema.json', 'policy')
    with pytest.raises(ValueError, match='^invalid_document$'):
        validate_definition({'secret':'private'},'compare-result.schema.json','policy')
    with pytest.raises(ValueError, match='^unknown_definition$'):
        validate_definition({},'compare-result.schema.json','../../policy')
    with pytest.raises(ValueError, match='^unknown_schema$'):
        validate_definition({},'remote.schema.json','policy')
