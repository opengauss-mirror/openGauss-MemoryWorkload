"""Comparison gates use complete runs and retain the entire attempt denominator."""

from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
import json

import pytest

from flywheel_fixtures import native_run, put
from memory_bench_platform.flywheel.compare import (
    CompareOptions,
    ResolvedGroup,
    SnapshotInput,
    compare_groups,
    resolve_inputs,
)
from memory_bench_platform.flywheel.schema import sha256_json, validate_document
from memory_bench_platform.flywheel.snapshot import build_snapshot
from test_flywheel_schema import _comparison, SHA


@pytest.fixture
def template(tmp_path):
    return build_snapshot(native_run(tmp_path))


def options(**kw):
    return CompareOptions(primary_metrics=("step:memory:recall.p95_ms",), **kw)


def cohort(template, prefix, *, score=0.9, latency=100, count=3, policy=None):
    policy = policy or options().policy()
    inputs, attempts = [], []
    for index in range(count):
        snapshot = deepcopy(template)
        snapshot["run_id"] = f"{prefix}-{index}"
        snapshot["execution"]["declared_policy_sha256"] = sha256_json(policy)
        q = snapshot["quality"]
        q["cases"] = {f"case-{i}": int(i < round(score * 100)) for i in range(100)}
        if q["score_kind"] == "continuous":
            q["cases"] = {key: score for key in q["cases"]}
        q.update(
            primary_score=score,
            case_total=100,
            case_graded=100,
            evaluation_coverage=1.0,
            groups=(
                {key: dict(sample="sample", category="category") for key in q["cases"]}
                if q["score_kind"] == "continuous"
                else {}
            ),
            expected_case_set_sha256=SHA,
        )
        snapshot["protocol"]["expected_case_set_sha256"] = SHA
        snapshot["fingerprint"]["workload"]["protocol_sha256"] = sha256_json(
            snapshot["protocol"]
        )
        snapshot["performance"]["metrics"]["step:memory:recall"].update(
            samples_ms=[latency],
            count=1,
            success_rate=1.0,
            qps=100,
            p50_ms=latency,
            p95_ms=latency,
            p99_ms=latency,
        )
        inputs.append(
            SnapshotInput(
                snapshot,
                f"runs/{prefix}-{index}/reports/metric_snapshot.json",
                sha256_json(snapshot),
            )
        )
        attempts.append(
            dict(
                run_id=snapshot["run_id"],
                round=index + 1,
                combination="combo",
                status="completed",
                failure_kind=None,
                reason=None,
                started_at=snapshot["execution"]["started_at"],
                ended_at=snapshot["execution"]["ended_at"],
                preparation=dict(state_verified=True, state_digest=SHA),
            )
        )
    return ResolvedGroup(tuple(inputs), tuple(attempts), count, policy)


def change(group, fn):
    rows = []
    for item in group.inputs:
        s = deepcopy(item.snapshot)
        fn(s)
        rows.append(SnapshotInput(s, item.source_ref, sha256_json(s)))
    return replace(group, inputs=tuple(rows))


def compare(a, b, opt=None):
    result = compare_groups({"combo": a}, {"combo": b}, options=opt or options())
    # Task7 supplies archive metadata; all computed fields already obey its contract.
    envelope = _comparison()
    envelope.update(result)
    validate_document(envelope, "compare-result.schema.json")
    return result["combinations"]["combo"]


@pytest.mark.parametrize(
    "latency,score,verdict",
    [
        (80, 0.9, "improved"),
        (120, 0.9, "regressed"),
        (100, 0.9, "inconclusive"),
        (80, 0.86, "quality_regression"),
    ],
)
def test_main_verdicts_preserve_all_gates(template, latency, score, verdict):
    row = compare(
        cohort(template, "base"),
        cohort(template, "candidate", latency=latency, score=score),
    )
    assert row["verdict"] == verdict
    assert row["strength"] == "replicated"
    assert row["policy_predeclared"] is True
    assert row["quality_gate"]["state"] == ("regressed" if score == 0.86 else "passed")
    assert set(row) >= {
        "quality_gate",
        "required_gate",
        "reliability_gate",
        "attempts",
        "excluded_runs",
    }


@pytest.mark.parametrize(
    "latency,want", [(105, "inconclusive"), (104, "passed"), (106, "regressed")]
)
def test_guardrail_strict_boundary(template, latency, want):
    row = compare(cohort(template, "b"), cohort(template, "c", latency=latency))
    assert row["metrics"]["step:memory:recall"]["guardrail"] == want


def test_min_effect_equality_does_not_prove_improvement(template):
    assert (
        compare(cohort(template, "b"), cohort(template, "c", latency=95))["verdict"]
        == "inconclusive"
    )


@pytest.mark.parametrize(
    "count,strength", [(1, "indicative"), (2, "moderate"), (3, "replicated")]
)
def test_repeat_strength_never_skips_minimum_runs(template, count, strength):
    row = compare(
        cohort(template, "b", count=count),
        cohort(template, "c", count=count, latency=80),
    )
    assert row["strength"] == strength
    assert row["verdict"] == ("improved" if count == 3 else "inconclusive")


@pytest.mark.parametrize("coverage", [0.949, 0.99, 0])
def test_incomplete_scoring_cannot_pass_quality(template, coverage):
    b = change(
        cohort(template, "c", latency=80),
        lambda s: s["quality"].update(evaluation_coverage=coverage),
    )
    row = compare(cohort(template, "b"), b)
    assert row["quality_gate"]["state"] == "inconclusive"
    assert row["verdict"] == "inconclusive"


@pytest.mark.parametrize(
    "gap", ["empty", "unknown", "wrong_score", "wrong_cases", "untrusted_aggregation"]
)
def test_quality_must_be_complete_and_recomputed(template, gap):
    def corrupt(s):
        q = s["quality"]
        if gap == "empty":
            q["cases"] = {}
        elif gap == "unknown":
            q["capability"] = "unknown"
        elif gap == "wrong_score":
            q["primary_score"] = 1.0
        elif gap == "wrong_cases":
            q["cases"]["another-case"] = q["cases"].pop("case-0")
        else:
            q["aggregation"]["implementation_sha256"] = "b" * 64

    row = compare(
        cohort(template, "b"), change(cohort(template, "c", latency=80), corrupt)
    )
    assert row["quality_gate"]["state"] == "inconclusive"
    assert row["verdict"] != "improved"


def test_missing_required_recall_is_not_removed_by_intersection(template):
    opt = CompareOptions(
        primary_metrics=("step:memory:ingest.p95_ms",),
        required_metrics=("step:memory:ingest.p95_ms", "step:memory:recall.p95_ms"),
    )
    a = cohort(template, "b", policy=opt.policy())
    b = cohort(template, "c", latency=50, policy=opt.policy())
    a = change(
        a,
        lambda s: s["performance"]["metrics"].update(
            {
                "step:memory:ingest": deepcopy(
                    s["performance"]["metrics"]["step:memory:recall"]
                )
            }
        ),
    )

    def candidate(s):
        metric = s["performance"]["metrics"].pop("step:memory:recall")
        s["performance"]["metrics"]["step:memory:ingest"] = metric

    row = compare(a, change(b, candidate), opt)
    assert row["verdict"] == "inconclusive"
    assert "step:memory:recall.p95_ms" in row["required_gate"]["missing_metrics"]


@pytest.mark.parametrize(
    "failure,want",
    [
        ("system_failure", "regressed"),
        ("harness_failure", "inconclusive"),
        ("unknown_failure", "inconclusive"),
    ],
)
def test_failed_attempts_remain_in_denominator(template, failure, want):
    b = cohort(template, "c", count=1, latency=50)
    failed = [
        {
            **b.attempts[0],
            "run_id": f"failed-{i}",
            "round": i + 2,
            "status": "failed",
            "failure_kind": failure,
        }
        for i in range(9)
    ]
    b = replace(b, attempts=b.attempts + tuple(failed), planned_count=10)
    row = compare(cohort(template, "b"), b)
    assert row["verdict"] == want
    assert row["reliability_gate"]["candidate"]["attempted"] == 10
    assert (
        row["reliability_gate"]["candidate"][failure.replace("_failure", "_failures")]
        == 9
    )


@pytest.mark.parametrize("state", ["planned", "running", "not_started"])
def test_unfinished_plan_is_inconclusive(template, state):
    b = cohort(template, "c", latency=50)
    b = replace(
        b,
        attempts=b.attempts + ({**b.attempts[0], "run_id": "extra", "status": state},),
        planned_count=4,
    )
    assert compare(cohort(template, "b"), b)["verdict"] == "inconclusive"


def test_request_success_drop_boundary_is_exact(template):
    a = cohort(template, "b")
    b = cohort(template, "c", latency=80)
    b = change(
        b,
        lambda s: s["performance"]["metrics"]["step:memory:recall"].update(
            success_rate=0.99
        ),
    )
    assert compare(a, b)["reliability_gate"]["state"] == "passed"
    b = change(
        b,
        lambda s: s["performance"]["metrics"]["step:memory:recall"].update(
            success_rate=0.989
        ),
    )
    assert compare(a, b)["reliability_gate"]["state"] == "regressed"


@pytest.mark.parametrize(
    "drift",
    ["judge", "resources", "models", "measurement", "source", "hardware", "variant"],
)
def test_fixed_condition_drift_is_incomparable(template, drift):
    b = cohort(template, "c", latency=50)

    def edit(s):
        if drift == "judge":
            s["protocol"]["quality"]["judge"]["model_id"] = "other"
        elif drift == "resources":
            s["protocol"]["resource_limits"]["memory"]["cpus"] = 8
        elif drift == "models":
            s["protocol"]["models"]["memory_llm"]["model_id"] = "other"
        elif drift == "measurement":
            s["protocol"]["measurement"]["configuration_sha256"] = "b" * 64
        elif drift == "source":
            s["performance"]["source"] = "profiling"
        elif drift == "hardware":
            s["hardware"]["facts"]["logical_cpus"] = 64
        else:
            s["fingerprint"]["variant"]["image_ids"]["agent"] = "sha256:" + "b" * 64
        s["fingerprint"]["workload"]["protocol_sha256"] = sha256_json(s["protocol"])

    assert compare(cohort(template, "b"), change(b, edit))["verdict"] == "incomparable"


def test_memory_variant_may_change_but_not_mix_within_a_side(template):
    b = change(
        cohort(template, "c", latency=80),
        lambda s: s["fingerprint"]["variant"]["image_ids"].update(
            memory="sha256:" + "b" * 64
        ),
    )
    assert compare(cohort(template, "b"), b)["verdict"] == "improved"
    s = deepcopy(b.inputs[0].snapshot)
    s["fingerprint"]["variant"]["image_ids"]["memory"] = "sha256:" + SHA
    b = replace(
        b,
        inputs=(SnapshotInput(s, b.inputs[0].source_ref, sha256_json(s)),)
        + b.inputs[1:],
    )
    assert compare(cohort(template, "b"), b)["verdict"] == "incomparable"


def test_posthoc_policy_and_carry_over_do_not_claim_controlled_improvement(template):
    a = cohort(template, "b")
    b = cohort(template, "c", latency=80)
    row = compare(a, b, replace(options(), min_effect=0.01))
    assert row["policy_predeclared"] is False
    assert row["verdict"] == "inconclusive"

    def carry(s):
        s["protocol"]["state"]["policy"] = "carry_over"
        s["fingerprint"]["workload"]["protocol_sha256"] = sha256_json(s["protocol"])

    assert (
        compare(change(a, carry), change(b, carry))["quality_gate"]["state"]
        == "inconclusive"
    )


def test_no_metric_policy_keeps_observations_but_cannot_improve(template):
    a = replace(cohort(template, "b"), comparison_policy=None)
    b = replace(cohort(template, "c", latency=80), comparison_policy=None)
    row = compare(a, b, CompareOptions())
    assert (
        row["verdict"] == "inconclusive" and "missing_metric_policy" in row["reasons"]
    )
    assert row["metrics"]["step:memory:recall"]["p95_ms"]["candidate"] == 80


def test_determinism_hash_checks_and_input_immutability(template):
    a, b = cohort(template, "b"), cohort(template, "c", latency=80)
    before = deepcopy((a, b))
    x = compare(a, b)
    y = compare(
        replace(a, inputs=tuple(reversed(a.inputs))),
        replace(b, inputs=b.inputs + b.inputs),
    )
    assert x == y and (a, b) == before
    assert x["seeds"]["quality"] is not None
    bad = replace(
        b, inputs=(replace(b.inputs[0], snapshot_sha256="b" * 64),) + b.inputs[1:]
    )
    with pytest.raises(ValueError):
        compare(a, bad)


@pytest.mark.parametrize(
    "kw",
    [
        {"min_runs": 2},
        {"bootstrap_iterations": 10},
        {"max_system_failure_rate": 0.1},
        {"alpha": float("nan")},
        {"primary_metrics": ("agent.p95_ms",)},
    ],
)
def test_invalid_or_relaxed_policy_is_rejected(kw):
    with pytest.raises(ValueError):
        CompareOptions(**kw)


def test_options_are_immutable():
    with pytest.raises(FrozenInstanceError):
        options().min_runs = 5


def test_only_one_side_and_zero_usable_runs_are_not_dropped(template):
    a = cohort(template, "b")
    b = change(
        cohort(template, "c"),
        lambda s: s["validity"].update(valid=False, excluded_reason="run_invalid"),
    )
    assert compare(a, b)["verdict"] == "invalid"
    c = cohort(template, "c")
    result = compare_groups(
        {
            "only-base": replace(
                a, attempts=tuple({**r, "combination": "only-base"} for r in a.attempts)
            )
        },
        {
            "only-candidate": replace(
                c,
                attempts=tuple(
                    {**r, "combination": "only-candidate"} for r in c.attempts
                ),
            )
        },
        options=options(),
    )
    assert set(result["combinations"]) == {"only-base", "only-candidate"}
    assert result["total_verdict"] == "inconclusive"


def test_resolver_builds_missing_snapshot_without_modifying_archive(tmp_path):
    run = native_run(tmp_path)
    before = {str(p): p.read_bytes() for p in run.rglob("*") if p.is_file()}
    groups = resolve_inputs([run, run], cwd=tmp_path)
    assert len(groups["combo"].inputs) == 1
    assert not (run / "reports/metric_snapshot.json").exists()
    assert before == {str(p): p.read_bytes() for p in run.rglob("*") if p.is_file()}


def test_resolver_retains_failed_and_planned_experiment_attempts(tmp_path, template):
    root = tmp_path
    run = root / "runs" / "b-0"
    run.mkdir(parents=True)
    g = cohort(template, "b", count=1)
    put(run, "reports/metric_snapshot.json", g.inputs[0].snapshot)
    attempts = [
        g.attempts[0],
        {
            **g.attempts[0],
            "run_id": "reset-failed",
            "round": 2,
            "status": "failed",
            "failure_kind": "system_failure",
        },
        {
            **g.attempts[0],
            "run_id": "not-run",
            "round": 3,
            "status": "planned",
            "started_at": None,
            "ended_at": None,
        },
    ]
    suite = root / "runs/suite"
    put(
        suite,
        "suite_summary.json",
        {
            "combinations": [
                {"combination": "combo", "run_id": "b-0", "status": "passed"}
            ]
        },
    )
    exp = root / "runs/experiments/test"
    put(
        exp,
        "experiment.json",
        {
            "schema": "profiling-experiment/2",
            "repeat": 3,
            "suite_dirs": [str(suite)],
            "attempts": attempts,
            "comparison_policy": options().policy(),
        },
    )
    group = resolve_inputs([exp, exp], cwd=root)["combo"]
    assert (
        len(group.inputs) == 1 and len(group.attempts) == 3 and group.planned_count == 3
    )
    assert (
        next(a for a in group.attempts if a["run_id"] == "reset-failed")["failure_kind"]
        == "system_failure"
    )


def test_resolver_rejects_conflicting_run_identity(tmp_path, template):
    a, b = tmp_path / "a", tmp_path / "b"
    put(a, "reports/metric_snapshot.json", template)
    other = deepcopy(template)
    other["quality"]["primary_score"] = 0.8
    put(b, "reports/metric_snapshot.json", other)
    with pytest.raises(ValueError):
        resolve_inputs([a, b], cwd=tmp_path)


def test_continuous_primary_drop_is_not_replaced_by_boolean_pass_rate(tmp_path):
    template = build_snapshot(native_run(tmp_path, "beam"))
    row = compare(
        cohort(template, "b", score=0.5), cohort(template, "c", score=0.459, latency=80)
    )
    assert row["quality_gate"]["state"] == "regressed"
    assert row["quality_gate"]["delta_quality"] == pytest.approx(-0.041)
    assert row["verdict"] == "quality_regression"


@pytest.mark.parametrize(
    "state,want",
    [
        ("passed", "not_applicable"),
        ("failed", "inconclusive"),
        ("missing", "inconclusive"),
        ("false_pass", "inconclusive"),
    ],
)
def test_performance_only_requires_declared_correctness_checks(template, state, want):
    def edit(s):
        s["protocol"]["quality"].update(
            capability="performance_only",
            primary_metric=None,
            aggregation=None,
            judge=None,
            correctness_checks=[
                dict(id="check", metric="nonempty", operator="eq", threshold=True)
            ],
        )
        s["fingerprint"]["workload"]["protocol_sha256"] = sha256_json(s["protocol"])
        s["quality"].update(
            capability="performance_only",
            score_kind=None,
            primary_metric=None,
            primary_score=None,
            aggregation=None,
            case_total=None,
            case_graded=None,
            evaluation_coverage=None,
            expected_case_set_sha256=None,
            cases={},
            groups={},
            correctness_checks=[
                dict(
                    id="check",
                    state=(
                        "unavailable"
                        if state == "missing"
                        else "failed" if state == "failed" else "passed"
                    ),
                    observed=None if state == "missing" else state == "passed",
                    reason=None,
                )
            ],
        )

    a = change(cohort(template, "b"), edit)
    b = change(cohort(template, "c", latency=80), edit)
    row = compare(a, b)
    assert row["quality_gate"]["state"] == want
    assert row["verdict"] == ("improved" if state == "passed" else "inconclusive")


def test_mixed_retains_both_fast_and_regressed_metrics(template):
    opt = CompareOptions(
        primary_metrics=("step:memory:ingest.p95_ms",),
        required_metrics=("step:memory:ingest.p95_ms", "step:memory:recall.p95_ms"),
    )

    def add_ingest(s, latency):
        m = deepcopy(s["performance"]["metrics"]["step:memory:recall"])
        m.update(samples_ms=[latency], p50_ms=latency, p95_ms=latency, p99_ms=latency)
        s["performance"]["metrics"]["step:memory:ingest"] = m

    a = change(cohort(template, "b", policy=opt.policy()), lambda s: add_ingest(s, 100))
    b = change(
        cohort(template, "c", latency=120, policy=opt.policy()),
        lambda s: add_ingest(s, 80),
    )
    row = compare(a, b, opt)
    assert row["verdict"] == "mixed"
    assert row["metrics"]["step:memory:recall"]["guardrail"] == "regressed"


@pytest.mark.parametrize(
    "verdicts,want",
    [
        (("improved", "regressed"), "mixed"),
        (("invalid", "quality_regression"), "quality_regression"),
        (("incomparable", "invalid"), "invalid"),
        (("incomparable", "mixed"), "incomparable"),
        (("regressed", "inconclusive"), "regressed"),
        (("improved", "inconclusive"), "inconclusive"),
        (("improved", "improved"), "improved"),
    ],
)
def test_total_priority(template, verdicts, want):
    baseline = {}
    candidate = {}
    by_group = {}
    for i, state in enumerate(verdicts):
        name = f"combo-{i}"
        a = cohort(template, f"base-{i}")
        b = cohort(
            template,
            f"candidate-{i}",
            latency=(
                80
                if state in ("improved", "quality_regression")
                else 120 if state in ("regressed", "mixed") else 100
            ),
            score=0.86 if state == "quality_regression" else 0.9,
        )
        if state == "invalid":
            b = change(
                b,
                lambda s: s["validity"].update(
                    valid=False, excluded_reason="run_invalid"
                ),
            )
        elif state == "incomparable":
            b = change(b, lambda s: s["hardware"]["facts"].update(logical_cpus=64))
        elif state == "mixed":
            opt = CompareOptions(
                primary_metrics=("step:memory:ingest.p95_ms",),
                required_metrics=(
                    "step:memory:ingest.p95_ms",
                    "step:memory:recall.p95_ms",
                ),
            )
            a = cohort(template, f"base-{i}", policy=opt.policy())
            b = cohort(template, f"candidate-{i}", latency=120, policy=opt.policy())

            def ingest(s, latency):
                metric = deepcopy(s["performance"]["metrics"]["step:memory:recall"])
                metric.update(
                    samples_ms=[latency], p50_ms=latency, p95_ms=latency, p99_ms=latency
                )
                s["performance"]["metrics"]["step:memory:ingest"] = metric

            a = change(a, lambda s: ingest(s, 100))
            b = change(b, lambda s: ingest(s, 80))
            by_group[name] = opt
        baseline[name] = replace(
            a, attempts=tuple({**r, "combination": name} for r in a.attempts)
        )
        candidate[name] = replace(
            b, attempts=tuple({**r, "combination": name} for r in b.attempts)
        )
    result = compare_groups(
        baseline, candidate, options=options(), options_by_group=by_group
    )
    assert (
        tuple(
            result["combinations"][f"combo-{i}"]["verdict"]
            for i in range(len(verdicts))
        )
        == verdicts
    )
    assert result["total_verdict"] == want


@pytest.mark.parametrize("gap", ["samples", "success", "zero_baseline"])
def test_missing_or_zero_denominator_never_produces_nan_or_improvement(template, gap):
    a = cohort(template, "b", latency=0 if gap == "zero_baseline" else 100)
    b = cohort(template, "c", latency=80)
    if gap != "zero_baseline":
        b = change(
            b,
            lambda s: s["performance"]["metrics"]["step:memory:recall"].update(
                **({"samples_ms": []} if gap == "samples" else {"success_rate": None})
            ),
        )
    row = compare(a, b)
    assert row["verdict"] == "inconclusive"
    assert row["metrics"]["step:memory:recall"]["guardrail"] == "inconclusive"


def test_system_failure_in_invalid_snapshot_is_counted(template):
    b = change(
        cohort(template, "c", latency=80),
        lambda s: (
            s["validity"].update(valid=False, excluded_reason="execution_failure"),
            s["execution"].update(failure_kind="system_failure"),
        ),
    )
    b = replace(
        b,
        inputs=b.inputs + (cohort(template, "extra", count=1, latency=80).inputs[0],),
        attempts=b.attempts + ({**b.attempts[0], "run_id": "extra-0", "round": 4},),
        planned_count=4,
    )
    row = compare(cohort(template, "b"), b)
    assert row["reliability_gate"]["candidate"]["system_failures"] == 3
    assert row["reliability_gate"]["candidate"]["attempted"] == 4
    assert row["verdict"] == "regressed"


def test_conflicting_identity_across_sides_is_an_input_error(template):
    with pytest.raises(ValueError, match="conflicting_run_identity"):
        compare(cohort(template, "same"), cohort(template, "same", latency=80))


def test_resolver_v1_never_upgrades_missing_attempt_plan(tmp_path, template):
    run = tmp_path / "runs/b-0"
    s = cohort(template, "b", count=1).inputs[0].snapshot
    put(run, "reports/metric_snapshot.json", s)
    suite = tmp_path / "runs/suite"
    put(
        suite,
        "suite_summary.json",
        {"combinations": [dict(combination="combo", run_id="b-0", status="passed")]},
    )
    exp = tmp_path / "runs/experiments/legacy"
    put(
        exp,
        "experiment.json",
        {"schema": "profiling-experiment/1", "suite_dir": str(suite)},
    )
    group = resolve_inputs([exp], cwd=tmp_path)["combo"]
    assert group.planned_count is None
    assert len(group.attempts) == 1 and len(group.inputs) == 1
    assert compare(group, replace(group, inputs=()))["verdict"] == "invalid"


@pytest.mark.parametrize("problem", ["path_escape", "unplanned_run", "wrong_run_id"])
def test_resolver_rejects_untrusted_or_inconsistent_manifest_links(
    tmp_path, template, problem
):
    g = cohort(template, "b", count=1)
    attempts = list(g.attempts)
    child = tmp_path / "runs/b-0"
    put(child, "reports/metric_snapshot.json", g.inputs[0].snapshot)
    suite = tmp_path / "runs/suite"
    put(
        suite,
        "suite_summary.json",
        {"combinations": [dict(combination="combo", run_id="b-0", status="passed")]},
    )
    if problem == "wrong_run_id":
        put(
            child,
            "reports/metric_snapshot.json",
            cohort(template, "other", count=1).inputs[0].snapshot,
        )
    if problem == "unplanned_run":
        attempts = []
    exp = tmp_path / "runs/experiments/current"
    put(
        exp,
        "experiment.json",
        dict(
            schema="profiling-experiment/2",
            repeat=1,
            attempts=attempts,
            suite_dirs=["../../suite"] if problem == "path_escape" else [str(suite)],
        ),
    )
    with pytest.raises(ValueError):
        resolve_inputs([exp], cwd=tmp_path)


def test_gate_method_version_is_archived_and_changes_seed(template):
    a, b = cohort(template, "b"), cohort(template, "c", latency=80)
    before = compare_groups({"combo": a}, {"combo": b}, options=options())
    after = compare_groups(
        {"combo": a},
        {"combo": b},
        options=replace(options(), method_version="compare/v2"),
    )
    assert before["method_versions"] != after["method_versions"]
    assert (
        before["combinations"]["combo"]["seeds"]
        != after["combinations"]["combo"]["seeds"]
    )


def test_resolver_supports_explicit_external_run_collection(tmp_path, template):
    cwd = tmp_path / "caller"
    cwd.mkdir()
    runs = tmp_path / "external/runs"
    put(
        runs / "b-0",
        "reports/metric_snapshot.json",
        cohort(template, "b", count=1).inputs[0].snapshot,
    )
    suite = runs / "suite"
    put(
        suite,
        "suite_summary.json",
        {"combinations": [dict(combination="combo", run_id="b-0", status="passed")]},
    )
    exp = runs / "experiments/old"
    put(
        exp,
        "experiment.json",
        {"schema": "profiling-experiment/1", "suite_dir": str(suite)},
    )
    assert len(resolve_inputs([exp], cwd=cwd)["combo"].inputs) == 1


def test_excluded_run_reason_and_no_improvement_reason_are_retained(template):
    b = cohort(template, "c")
    invalid = change(
        cohort(template, "measurement", count=1),
        lambda s: (
            s["validity"].update(
                valid=False, excluded_reason="quality_summary_mismatch"
            ),
            s["execution"].update(failure_kind="harness_failure"),
        ),
    )
    b = replace(
        b,
        inputs=b.inputs + invalid.inputs,
        attempts=b.attempts + invalid.attempts,
        planned_count=4,
    )
    row = compare(cohort(template, "b"), b)
    assert row["excluded_runs"][0]["reason"] == "quality_summary_mismatch"
    assert "no_primary_improvement" in row["reasons"]


def test_known_hardware_disagreement_is_not_hidden_by_first_missing_value(template):
    a = cohort(template, "b")
    b = cohort(template, "c", latency=80)
    first = deepcopy(a.inputs[0].snapshot)
    first["hardware"]["facts"]["logical_cpus"] = None
    a = replace(
        a,
        inputs=(
            SnapshotInput(
                first, "runs/b-0/reports/metric_snapshot.json", sha256_json(first)
            ),
        )
        + a.inputs[1:],
    )
    b = change(b, lambda s: s["hardware"]["facts"].update(logical_cpus=64))
    assert compare(a, b)["verdict"] == "incomparable"


def test_optimized_memory_version_alias_is_allowed(template):
    a = change(
        cohort(template, "b"),
        lambda s: s["fingerprint"]["variant"]["versions"].update(ogmemory="1.0"),
    )
    b = change(
        cohort(template, "c", latency=80),
        lambda s: s["fingerprint"]["variant"]["versions"].update(ogmemory="2.0"),
    )
    assert compare(a, b)["verdict"] == "improved"


def test_missing_first_source_does_not_hide_known_source_mixing(template):
    a = cohort(template, "b")
    first = deepcopy(a.inputs[0].snapshot)
    first["performance"].update(source="unavailable", metrics={})
    a = replace(
        a,
        inputs=(
            SnapshotInput(
                first, "runs/b-0/reports/metric_snapshot.json", sha256_json(first)
            ),
        )
        + a.inputs[1:],
    )
    b = change(
        cohort(template, "c", latency=80),
        lambda s: s["performance"].update(source="profiling"),
    )
    assert compare(a, b)["verdict"] == "incomparable"


def manifest(root, group, *, version="2", repeat=3, attempts=None, suite_rows=None):
    for item in group.inputs:
        put(
            root / "runs" / item.snapshot["run_id"],
            "reports/metric_snapshot.json",
            item.snapshot,
        )
    suite = root / "runs/suite"
    rows = (
        suite_rows
        if suite_rows is not None
        else [
            dict(combination="combo", run_id=i.snapshot["run_id"], status="passed")
            for i in group.inputs
        ]
    )
    put(suite, "suite_summary.json", dict(combinations=rows))
    exp = root / "runs/experiments/current"
    put(
        exp,
        "experiment.json",
        dict(
            schema="profiling-experiment/" + version,
            repeat=repeat,
            attempts=list(group.attempts) if attempts is None else attempts,
            suite_dirs=[str(suite)],
            comparison_policy=group.comparison_policy,
        ),
    )
    return exp


def test_live_archive_rejects_stale_snapshot_after_final_failure(tmp_path):
    run = native_run(tmp_path)
    snapshot = build_snapshot(run)
    put(run, "reports/metric_snapshot.json", snapshot)
    record = json.loads((run / "run.json").read_text())
    record["environment"]["experiment_evidence"].update(
        failure_kind="system_failure", state_verified=False
    )
    put(run, "run.json", record)
    with pytest.raises(ValueError, match="stale_snapshot"):
        resolve_inputs([run], cwd=tmp_path)
    # Immutable snapshot copies remain independent of later changes to the source run.
    frozen = tmp_path / "immutable"
    put(frozen, "reports/metric_snapshot.json", snapshot)
    assert len(resolve_inputs([frozen], cwd=tmp_path)["default"].inputs) == 1


@pytest.mark.parametrize("bad", ["suite_failure", "same_round", "duplicate_id"])
def test_v2_attempt_manifest_cannot_hide_suite_failure_or_duplicate_rounds(
    tmp_path, template, bad
):
    g = cohort(template, "c", latency=80)
    attempts = deepcopy(list(g.attempts))
    rows = [
        dict(combination="combo", run_id=i.snapshot["run_id"], status="passed")
        for i in g.inputs
    ]
    repeat = 3
    if bad == "suite_failure":
        rows[0].update(
            status="failed", experiment_evidence=dict(failure_kind="system_failure")
        )
    elif bad == "same_round":
        for a in attempts:
            a["round"] = 1
    else:
        attempts.append(deepcopy(attempts[0]))
        repeat = 4
    exp = manifest(tmp_path, g, attempts=attempts, repeat=repeat, suite_rows=rows)
    with pytest.raises(ValueError):
        resolve_inputs([exp], cwd=tmp_path)


def test_v1_repeat_and_attempt_fields_never_create_a_verified_plan(tmp_path, template):
    exp = manifest(tmp_path, cohort(template, "c", latency=80), version="1")
    group = resolve_inputs([exp], cwd=tmp_path)["combo"]
    assert group.planned_count is None
    assert compare(cohort(template, "b"), group)["verdict"] == "inconclusive"


@pytest.mark.parametrize(
    "field",
    [
        "benchmark_implementation_sha256",
        "quality.prompt_sha256",
        "quality.settings_sha256",
        "measurement.retry_sha256",
        "measurement.timeout_sha256",
        "measurement.configuration_sha256",
        "measurement.extractor_version",
        "state.preparation_sha256",
        "models.memory_llm.provider_class",
    ],
)
def test_missing_applicable_control_fields_never_prove_improvement(template, field):
    def missing(s):
        obj = s["protocol"]
        parts = field.split(".")
        for k in parts[:-1]:
            obj = obj[k]
        obj[parts[-1]] = None
        s["fingerprint"]["workload"]["protocol_sha256"] = sha256_json(s["protocol"])

    row = compare(
        change(cohort(template, "b"), missing),
        change(cohort(template, "c", latency=80), missing),
    )
    assert row["verdict"] == "inconclusive"
    assert row["strength"] != "replicated"


@pytest.mark.parametrize(
    "conflict", ["unavailable_source", "hardware_label", "reset_preparation"]
)
def test_conflicting_controls_do_not_prove_improvement(template, conflict):
    a, b = cohort(template, "b"), cohort(template, "c", latency=80)
    if conflict == "unavailable_source":
        b = change(b, lambda s: s["performance"].update(source="unavailable"))
    elif conflict == "hardware_label":
        b = change(b, lambda s: s["hardware"].update(profile="different"))
    else:
        b = replace(
            b,
            attempts=tuple(
                {**r, "preparation": dict(state_verified=False, state_digest="b" * 64)}
                for r in b.attempts
            ),
        )
    row = compare(a, b)
    assert row["verdict"] != "improved"
    assert row["strength"] != "replicated"


def test_read_only_final_evidence_accepts_pre_run_unverified_state(template):
    def readonly(s):
        s["protocol"]["state"]["policy"] = "read_only_seeded"
        s["fingerprint"]["workload"]["protocol_sha256"] = sha256_json(s["protocol"])

    a, b = change(cohort(template, "b"), readonly), change(
        cohort(template, "c", latency=80), readonly
    )

    def pre(group):
        return replace(
            group,
            attempts=tuple(
                {**r, "preparation": dict(state_verified=False, state_digest=SHA)}
                for r in group.attempts
            ),
        )

    assert compare(pre(a), pre(b))["verdict"] == "improved"


def test_beam_group_weights_cannot_change_for_the_same_fixed_case_set(tmp_path):
    t = build_snapshot(native_run(tmp_path, "beam"))
    a, b = cohort(t, "b", score=0.5), cohort(t, "c", score=0.5, latency=80)

    def layout(s, candidate=False):
        q = s["quality"]
        q.update(case_total=3, case_graded=3)
        q["cases"] = {
            "c1": 0 if candidate else 0.5,
            "c2": 0 if candidate else 0.5,
            "c3": 1 if candidate else 0.5,
        }
        q["groups"] = {
            key: dict(
                sample="other" if key == "c3" and candidate else "sample",
                category="category",
            )
            for key in q["cases"]
        }

    row = compare(change(a, layout), change(b, lambda s: layout(s, True)))
    assert (
        row["quality_gate"]["state"] == "inconclusive" and row["verdict"] != "improved"
    )


def test_scored_quality_must_match_the_frozen_capability(template):
    def unknown(s):
        s["protocol"]["quality"]["capability"] = "unknown"
        s["fingerprint"]["workload"]["protocol_sha256"] = sha256_json(s["protocol"])

    assert (
        compare(
            change(cohort(template, "b"), unknown),
            change(cohort(template, "c", latency=80), unknown),
        )["quality_gate"]["state"]
        == "inconclusive"
    )


def test_duplicate_performance_check_ids_cannot_skip_quality(template):
    def duplicate(s):
        declarations = [
            dict(id="check", metric="nonempty", operator="eq", threshold=value)
            for value in (True, False)
        ]
        s["protocol"]["quality"].update(
            capability="performance_only",
            primary_metric=None,
            aggregation=None,
            judge=None,
            correctness_checks=declarations,
        )
        s["fingerprint"]["workload"]["protocol_sha256"] = sha256_json(s["protocol"])
        s["quality"].update(
            capability="performance_only",
            score_kind=None,
            primary_metric=None,
            primary_score=None,
            aggregation=None,
            case_total=None,
            case_graded=None,
            evaluation_coverage=None,
            expected_case_set_sha256=None,
            cases={},
            groups={},
            correctness_checks=[
                dict(id="check", state="passed", observed=True, reason=None)
            ]
            * 2,
        )

    row = compare(
        change(cohort(template, "b"), duplicate),
        change(cohort(template, "c", latency=80), duplicate),
    )
    assert (
        row["quality_gate"]["state"] == "inconclusive" and row["verdict"] != "improved"
    )


def test_inferred_default_group_yields_to_explicit_suite_in_either_order(
    tmp_path, template
):
    exp = manifest(tmp_path, cohort(template, "c"), version="1")
    run = tmp_path / "runs/c-0"
    for paths in ([run, exp], [exp, run]):
        groups = resolve_inputs(paths, cwd=tmp_path)
        assert set(groups) == {"combo"} and len(groups["combo"].inputs) == 3


def test_conflicting_legacy_suites_are_rejected_in_both_orders(tmp_path, template):
    run = tmp_path / "runs/c-0"
    put(
        run,
        "reports/metric_snapshot.json",
        cohort(template, "c", count=1).inputs[0].snapshot,
    )
    a, b = tmp_path / "runs/a", tmp_path / "runs/b"
    put(
        a,
        "suite_summary.json",
        dict(combinations=[dict(combination="combo", run_id="c-0", status="passed")]),
    )
    put(
        b,
        "suite_summary.json",
        dict(
            combinations=[
                dict(
                    combination="combo",
                    run_id="c-0",
                    status="failed",
                    experiment_evidence=dict(failure_kind="system_failure"),
                )
            ]
        ),
    )
    for paths in ([a, b], [b, a]):
        with pytest.raises(ValueError):
            resolve_inputs(paths, cwd=tmp_path)


def test_original_policy_order_and_direct_declared_policy_are_preserved(
    tmp_path, template
):
    policy = options().policy()
    policy.update(
        required_metrics=["step:memory:recall.p95_ms", "step:memory:ingest.p95_ms"],
        primary_metrics=["step:memory:recall.p95_ms"],
    )
    a, b = cohort(template, "b", policy=policy), cohort(
        template, "c", latency=80, policy=policy
    )

    def ingest(s):
        s["performance"]["metrics"].update(
            {
                "step:memory:ingest": deepcopy(
                    s["performance"]["metrics"]["step:memory:recall"]
                )
            }
        )

    a, b = change(a, ingest), change(b, ingest)
    row = compare(a, b, CompareOptions())
    assert (
        row["comparison_policy"] == policy
        and row["policy_predeclared"]
        and row["verdict"] == "improved"
    )
    run = tmp_path / "run"
    put(run, "reports/metric_snapshot.json", b.inputs[0].snapshot)
    put(run, "records/declared_policy.json", policy)
    group = resolve_inputs([run], cwd=tmp_path)["default"]
    assert group.comparison_policy == policy


def test_declared_agent_service_prefix_may_change(template):
    def agent(s, value):
        s["protocol"]["optimization_target"] = ["agent"]
        s["fingerprint"]["workload"]["protocol_sha256"] = sha256_json(s["protocol"])
        s["fingerprint"]["variant"]["image_ids"]["agent_combo"] = "sha256:" + value * 64

    assert (
        compare(
            change(cohort(template, "b"), lambda s: agent(s, "a")),
            change(cohort(template, "c", latency=80), lambda s: agent(s, "b")),
        )["verdict"]
        == "improved"
    )


def test_explicit_failure_and_start_time_override_unstarted_status(template):
    b = cohort(template, "c", latency=80)
    row = {
        **b.attempts[0],
        "run_id": "reset-failed",
        "status": "planned",
        "failure_kind": "system_failure",
        "round": 4,
    }
    b = replace(b, attempts=b.attempts + (row,), planned_count=4)
    result = compare(cohort(template, "b"), b)
    assert result["reliability_gate"]["candidate"]["attempted"] == 4
    assert result["reliability_gate"]["candidate"]["system_failures"] == 1
    assert result["verdict"] == "regressed"


def test_started_attempt_cannot_be_hidden_as_not_started(template):
    b = cohort(template, "c", latency=80)
    extra = {
        **b.attempts[0],
        "run_id": "interrupted",
        "status": "not_started",
        "round": 4,
    }
    row = compare(
        cohort(template, "b"),
        replace(b, attempts=b.attempts + (extra,), planned_count=4),
    )
    assert row["reliability_gate"]["candidate"]["attempted"] == 4
    assert row["reliability_gate"]["candidate"]["unknown_failures"] == 1
    assert row["verdict"] == "inconclusive"


def test_legacy_partial_failure_evidence_is_order_independent(tmp_path):
    paths = [tmp_path / "runs/a", tmp_path / "runs/b"]
    for path, kind in zip(paths, [None, "system_failure"]):
        put(
            path,
            "suite_summary.json",
            dict(
                combinations=[
                    dict(
                        combination="combo",
                        run_id="failed",
                        status="failed",
                        experiment_evidence=dict(failure_kind=kind),
                    )
                ]
            ),
        )
    a = resolve_inputs(paths, cwd=tmp_path)["combo"]
    b = resolve_inputs(list(reversed(paths)), cwd=tmp_path)["combo"]
    assert a == b
    assert a.attempts[0]["failure_kind"] == "system_failure"


def test_direct_declared_policy_survives_inferred_group_reassignment(
    tmp_path, template
):
    g = cohort(template, "c")
    exp = manifest(tmp_path, g, version="1")
    run = tmp_path / "runs/c-0"
    put(run, "records/declared_policy.json", g.comparison_policy)
    for paths in ([run, exp], [exp, run]):
        assert (
            resolve_inputs(paths, cwd=tmp_path)["combo"].comparison_policy
            == g.comparison_policy
        )


def test_memory_prefix_never_allows_token_proxy_variant_change(template):
    a = change(
        cohort(template, "b"),
        lambda s: s["fingerprint"]["variant"]["image_ids"].update(
            memory_token_proxy="sha256:" + "a" * 64
        ),
    )
    b = change(
        cohort(template, "c", latency=80),
        lambda s: s["fingerprint"]["variant"]["image_ids"].update(
            memory_token_proxy="sha256:" + "b" * 64
        ),
    )
    assert compare(a, b)["verdict"] == "incomparable"


def test_manifest_failed_without_kind_cannot_mask_suite_system_failure(
    tmp_path, template
):
    g = cohort(template, "c", count=1)
    failed = {**g.attempts[0], "status": "failed", "failure_kind": None}
    exp = manifest(
        tmp_path,
        g,
        repeat=1,
        attempts=[failed],
        suite_rows=[
            dict(
                combination="combo",
                run_id="c-0",
                status="failed",
                experiment_evidence=dict(failure_kind="system_failure"),
            )
        ],
    )
    with pytest.raises(ValueError):
        resolve_inputs([exp], cwd=tmp_path)


def test_explicit_run_inputs_count_the_selected_attempts_without_legacy_suite(
    tmp_path, template
):
    resolved = []
    for side, latency in (("b", 100), ("c", 80)):
        paths = []
        for item in cohort(template, side, latency=latency).inputs:
            run = tmp_path / "runs" / item.snapshot["run_id"]
            put(run, "reports/metric_snapshot.json", item.snapshot)
            put(run, "records/declared_policy.json", options().policy())
            paths.append(run)
        groups = resolve_inputs(paths, cwd=tmp_path)
        assert groups["default"].planned_count == 3
        resolved.append(groups)
    assert compare_groups(*resolved, options=options())["total_verdict"] == "improved"


@pytest.mark.parametrize("side", ["baseline", "candidate"])
def test_required_latency_gap_cannot_claim_improvement(template, side):
    a, b = cohort(template, "b"), cohort(template, "c", latency=80)

    def missing(s):
        s["performance"]["metrics"]["step:memory:recall"].update(
            count=100,
            samples_ms=[80 if side == "candidate" else 100],
            samples_truncated=False,
        )

    a, b = (change(a, missing), b) if side == "baseline" else (a, change(b, missing))
    row = compare(a, b)
    assert row["required_gate"]["state"] == "inconclusive"
    assert row["verdict"] == "inconclusive"
    assert row["metrics"]["step:memory:recall"]["guardrail"] == "inconclusive"


def test_explicit_default_quality_margin_overrides_archived_looser_margin(template):
    policy = options(quality_margin=0.05).policy()
    row = compare(
        cohort(template, "b", policy=policy),
        cohort(template, "c", policy=policy, score=0.87, latency=80),
        CompareOptions(quality_margin=0.01),
    )
    assert row["comparison_policy"]["quality_margin"] == 0.01
    assert row["policy_predeclared"] is False
    assert row["quality_gate"]["state"] == "regressed"
    assert row["verdict"] == "quality_regression"


def test_unspecified_thresholds_continue_to_inherit_archived_policy(template):
    policy = options(quality_margin=0.05).policy()
    row = compare(
        cohort(template, "b", policy=policy),
        cohort(template, "c", policy=policy, score=0.87, latency=80),
        CompareOptions(),
    )
    assert row["comparison_policy"] == policy
    assert row["policy_predeclared"] and row["verdict"] == "improved"


@pytest.mark.parametrize("state", ["planned", "not_started"])
def test_snapshot_start_evidence_counts_unsynced_manifest_attempt(
    tmp_path, template, state
):
    g = cohort(template, "c", latency=80)
    attempts = deepcopy(list(g.attempts))
    attempts[0].update(status=state, started_at=None, ended_at=None, failure_kind=None)
    exp = manifest(tmp_path, g, attempts=attempts, suite_rows=[])
    candidate = resolve_inputs([exp], cwd=tmp_path)["combo"]
    row = compare(cohort(template, "b"), candidate)
    assert row["reliability_gate"]["candidate"]["attempted"] == 3
    assert row["reliability_gate"]["candidate"]["unknown_failures"] == 1
    assert row["reliability_gate"]["candidate"]["completed"] == 2
    assert row["verdict"] == "inconclusive"


@pytest.mark.parametrize(
    "count,retained,full,truncated,want",
    [
        (100, 1, None, False, False),
        (3, 3, None, False, True),
        (10001, 10000, None, True, False),
        (10001, 10000, 10001, True, True),
        (10002, 10000, 10001, True, False),
        (100, 1, 100, False, False),
        (1, 1, 1, True, False),
        (10000, 10000, 10000, False, True),
        (0, 0, 0, False, False),
    ],
)
def test_latency_completeness_distinguishes_retention_from_missing_timings(
    count, retained, full, truncated, want
):
    from memory_bench_platform.flywheel.compare import _complete_latency

    metric = dict(count=count, samples_ms=[80] * retained, samples_truncated=truncated)
    if full is not None:
        metric["duration_count"] = full
    assert _complete_latency(metric) is want


def test_group_override_can_explicitly_select_default_quality_margin(template):
    policy = options(quality_margin=0.05).policy()
    result = compare_groups(
        {"combo": cohort(template, "b", policy=policy)},
        {"combo": cohort(template, "c", policy=policy, score=0.87, latency=80)},
        options=CompareOptions(),
        options_by_group={"combo": CompareOptions(quality_margin=0.01)},
    )
    row = result["combinations"]["combo"]
    assert row["comparison_policy"] is not None
    assert row["comparison_policy"]["quality_margin"] == 0.01
    assert row["verdict"] == "quality_regression" and not row["policy_predeclared"]


def test_explicit_default_effect_preserves_other_inherited_thresholds(template):
    policy = options(quality_margin=0.05, min_effect=0.2).policy()
    row = compare(
        cohort(template, "b", policy=policy),
        cohort(template, "c", policy=policy, latency=80),
        CompareOptions(min_effect=0.05),
    )
    assert row["comparison_policy"]["quality_margin"] == 0.05
    assert row["comparison_policy"]["min_effect"] == 0.05
    assert row["metrics"]["step:memory:recall"]["verdict"] == "improved"
    assert row["verdict"] == "inconclusive" and not row["policy_predeclared"]


@pytest.mark.parametrize("side", ["baseline", "candidate"])
@pytest.mark.parametrize(
    "failure,want",
    [
        ("harness_failure", "improved"),
        ("system_failure", "regressed"),
        ("unknown_failure", "inconclusive"),
    ],
)
def test_excluded_snapshot_cannot_change_numeric_comparability(
    template, side, failure, want
):
    a, b = cohort(template, "b"), cohort(template, "c", latency=80)
    extra = cohort(template, "a-excluded", count=1)
    attempt = {
        **extra.attempts[0],
        "round": 4,
        "status": "failed",
        "failure_kind": failure,
    }

    def attach(group, with_snapshot):
        inputs = group.inputs
        if with_snapshot:
            snapshot = deepcopy(extra.inputs[0].snapshot)
            snapshot["validity"].update(
                valid=False, excluded_reason="execution_failure"
            )
            snapshot["execution"].update(
                failure_kind=failure, declared_policy_sha256=None
            )
            snapshot["protocol"] = None
            snapshot["fingerprint"]["workload"].update(
                benchmark_id="foreign", protocol_sha256=None
            )
            snapshot["fingerprint"]["variant"]["image_ids"]["agent"] = (
                "sha256:" + "b" * 64
            )
            inputs += (
                SnapshotInput(
                    snapshot, extra.inputs[0].source_ref, sha256_json(snapshot)
                ),
            )
        return replace(
            group, inputs=inputs, attempts=group.attempts + (attempt,), planned_count=4
        )

    without, with_snapshot = [
        (
            compare(attach(a, stored), b)
            if side == "baseline"
            else compare(a, attach(b, stored))
        )
        for stored in (False, True)
    ]
    assert without["verdict"] == with_snapshot["verdict"] == want
    for field in (
        "workload",
        "baseline_key",
        "variant_diff",
        "quality_gate",
        "metrics",
        "reliability_gate",
    ):
        assert with_snapshot[field] == without[field]
    counts = with_snapshot["reliability_gate"][side]
    assert counts["attempted"] == 4 and counts["completed"] == 3
    assert counts[failure.replace("_failure", "_failures")] == 1
    assert len(with_snapshot["excluded_runs"]) == 1
    assert with_snapshot["excluded_runs"][0]["failure_kind"] == failure


def test_primary_metric_override_keeps_unspecified_required_guardrails(template):
    policy = options().policy()
    policy["required_metrics"].append("step:memory:ingest.p95_ms")
    a = cohort(template, "b", policy=policy)
    b = cohort(template, "c", policy=policy, latency=80)
    row = compare(a, b, options())
    assert row["comparison_policy"] == policy
    assert row["policy_sha256"] == sha256_json(policy)
    assert row["required_gate"]["missing_metrics"] == ["step:memory:ingest.p95_ms"]
    assert row["verdict"] == "inconclusive" and row["policy_predeclared"] is True


@pytest.mark.parametrize('bad_hash', [False, True])
def test_experiment_reader_preserves_combination_policies_even_without_runs(tmp_path, bad_hash):
    from memory_bench_platform.flywheel.compare import resolve_inputs
    from memory_bench_platform.flywheel.schema import sha256_json
    from memory_bench_platform.deployment_run import planned_attempt
    from test_flywheel_compare import options
    source = tmp_path / 'runs/experiments/test'; source.mkdir(parents=True)
    policies = {'one': options().policy(), 'two': options(quality_margin=.05).policy()}
    hashes = {k: sha256_json(v) for k, v in policies.items()}
    if bad_hash: hashes['one'] = '0' * 64
    (source / 'experiment.json').write_text(json.dumps({
        'schema': 'profiling-experiment/2', 'repeat': 1, 'comparison_policy': None,
        'comparison_policies': policies, 'policy_sha256_by_combination': hashes,
        'attempts': [planned_attempt(k, k, 1) for k in policies]}))
    if bad_hash:
        with pytest.raises(ValueError, match='policy_hash'):
            resolve_inputs([source], cwd=tmp_path)
    else:
        groups = resolve_inputs([source], cwd=tmp_path)
        assert {k: g.comparison_policy for k, g in groups.items()} == policies


def test_experiment_policy_summary_hash_is_verified(tmp_path):
    from memory_bench_platform.deployment_run import planned_attempt
    from memory_bench_platform.flywheel.compare import resolve_inputs
    from test_flywheel_compare import options
    source = tmp_path / 'runs/experiments/test'; source.mkdir(parents=True)
    (source / 'experiment.json').write_text(json.dumps({
        'schema': 'profiling-experiment/2', 'repeat': 1,
        'comparison_policy': options().policy(), 'policy_sha256': '0' * 64,
        'attempts': [planned_attempt('first', 'combo', 1)]}))
    with pytest.raises(ValueError, match='policy_hash'):
        resolve_inputs([source], cwd=tmp_path)
