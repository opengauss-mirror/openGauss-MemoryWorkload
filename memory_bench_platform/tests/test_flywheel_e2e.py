"""Synthetic timings exercise the public acceptance chain, not real performance."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import shutil

import pytest

from flywheel_fixtures import native_run, put
from memory_bench_platform.cli import main
from memory_bench_platform.flywheel.baseline import force_promote, promote_compare
from memory_bench_platform.flywheel.compare import (
    CompareOptions, ResolvedGroup, SnapshotInput, recompute_comparison, run_compare,
)
from memory_bench_platform.flywheel.schema import sha256_json, validate_document
from memory_bench_platform.result_analysis import analyze_run
from memory_bench_platform.flywheel.snapshot import build_snapshot
from test_flywheel_compare import change, cohort, manifest, options
from test_flywheel_schema import SHA


PRIVATE = ("UNIQUE_CUSTOMER_7eac_question", "UNIQUE_ANSWER_7eac",
           "sk-UNIQUE_CREDENTIAL_7eac", "https://private-7eac.invalid/v1",
           "UNIQUE_TEXT_CASE_ID_7eac", "private-user-7eac@example.invalid")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def native_batch(root, prefix, *, latency, variant):
    """Nine actual archive analyses feed E0/E1/E2; execution itself is synthetic."""
    policy = options().policy()
    inputs, attempts = [], []
    for index in range(3):
        run_id = f"{prefix}-{index}"
        source = native_run(root / "private" / run_id,
                            rows=[("private sample", "private category", 1)] * 100)
        run = root / "runs" / run_id
        run.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(source, run)
        for path in run.rglob("*.json"):
            path.write_text(path.read_text().replace('"run-1"', json.dumps(run_id)))
        cases, results = read(run / "records/cases.json"), read(run / "reports/case_results.json")
        for n, (case, result) in enumerate(zip(cases, results)):
            case["case_id"] = result["case_id"] = f"{PRIVATE[4]}-{n}"
            case["reference"]["question"] = PRIVATE[0]
            result.update(response=PRIVATE[1], rationale=PRIVATE[2])
        put(run, "records/cases.json", cases)
        put(run, "reports/case_results.json", results)
        record = read(run / "run.json")
        started = datetime.now(timezone.utc)
        record.update(started_at=started.isoformat(), ended_at=(started + timedelta(microseconds=1)).isoformat())
        record["config"]["data_path"] = PRIVATE[3]
        record["environment"]["private_identity"] = PRIVATE[5]
        put(run, "run.json", record)
        context = read(run / "records/deployment_context.json")
        context["declared_policy_sha256"] = sha256_json(policy)
        context["config_hashes"]["memory/config.json"] = variant
        context["preparation_result"]["round"] = index + 1
        context["protocol"]["expected_case_set_sha256"] = sha256_json(
            sorted([{k: v for k, v in c.items() if k != "run_id"} for c in cases], key=lambda c: c["case_id"]))
        put(run, "records/deployment_context.json", context)
        put(run, "records/declared_policy.json", policy)
        timing = read(run / "records/step_results.json")
        timing[0]["duration_ms"] = latency
        put(run, "records/step_results.json", timing)
        analyze_run(run)
        snapshot = read(run / "reports/metric_snapshot.json")
        validate_document(context, "deployment-context.schema.json")
        validate_document(snapshot, "metric-snapshot.schema.json")
        validate_document(read(run / "reports/findings.json"), "findings.schema.json")
        inputs.append(SnapshotInput(snapshot, f"runs/{run_id}/reports/metric_snapshot.json", sha256_json(snapshot)))
        attempts.append(dict(run_id=run_id, round=index + 1, combination="combo", status="completed",
                             failure_kind=None, reason=None, started_at=record["started_at"], ended_at=record["ended_at"],
                             preparation=dict(state_verified=True, state_digest=SHA)))
    return manifest(root, ResolvedGroup(tuple(inputs), tuple(attempts), 3, policy))


def cli_path(capsys, argv):
    main([str(x) for x in argv])
    from pathlib import Path
    return Path(capsys.readouterr().out.strip().splitlines()[-1])


def test_cli_controlled_chain_privacy_and_relocated_recomputation(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    registry = tmp_path / "baselines"
    monkeypatch.setenv("MEMORY_BENCH_BASELINE_DIR", str(registry))
    # The only shared identity exception is an explicitly chosen safe Git name.
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text('[user]\nname = Acceptance Maintainer\nemail = private-user-7eac@example.invalid\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    e0 = native_batch(tmp_path / "E0", "reference", latency=100, variant=SHA)
    baseline = cli_path(capsys, ["baseline", "promote", "--experiment", e0, "--force", "--reason", "initial reference"])
    initial = read(baseline)
    assert initial["current"]["promotion_kind"] == "initialization"
    assert initial["current"]["compare"] is None
    e1 = native_batch(tmp_path / "E1", "discovery", latency=80, variant="b" * 64)
    discovery = cli_path(capsys, ["compare", "--candidate", e1, "--against-baseline"])
    discovered = read(discovery / "compare.json")
    assert discovered["total_verdict"] == "improved" and discovered["role"] == "discovery"
    with pytest.raises(SystemExit) as rejected:
        main(["baseline", "promote", "--compare", str(discovery), "--reason", "must reject discovery"])
    assert rejected.value.code == 2 and read(baseline) == initial
    capsys.readouterr()
    e2 = native_batch(tmp_path / "E2", "confirmation", latency=80, variant="b" * 64)
    confirmation = cli_path(capsys, ["compare", "--candidate", e2, "--against-baseline", "--confirm-of", discovery])
    confirmed = read(confirmation / "compare.json")
    assert confirmed["total_verdict"] == "improved" and confirmed["role"] == "confirmation"
    assert confirmed["combinations"]["combo"]["strength"] == "replicated"
    cli_path(capsys, ["baseline", "promote", "--compare", confirmation, "--combination", "combo", "--reason", "fresh confirmation"])
    promoted = read(baseline)
    validate_document(promoted, "baseline.schema.json")
    assert promoted["current"]["source_run_ids"] == [f"confirmation-{i}" for i in range(3)]
    assert promoted["current"]["promoted_by"] == "Acceptance Maintainer"
    assert promoted["history"][0]["comparison_policy"] == initial["comparison_policy"]
    assert all("samples_ms" not in m for s in promoted["history"][0]["snapshots"] for m in s["performance"]["metrics"].values())

    # Only share the five schema-governed document kinds and new findings HTML,
    # never the native report sections that intentionally show local QA content.
    shared = []
    for phase in ("E0", "E1", "E2"):
        for run in (tmp_path / phase / "runs").glob("*-*"):
            shared += [run / "records/deployment_context.json", run / "reports/metric_snapshot.json", run / "reports/findings.json"]
            fragment = (run / "reports/run_report.html").read_text().split('<section id="run-findings"', 1)[1].split('</section>', 1)[0]
            assert all(sentinel not in fragment for sentinel in PRIVATE)
    shared += [baseline]
    for directory in (discovery, confirmation):
        for path in directory.rglob("*.json"):
            value = read(path)
            schemas = {"metric-snapshot/1": "metric-snapshot", "compare-result/1": "compare-result",
                       "findings/1": "findings", "baseline/1": "baseline"}
            if value["schema"] in schemas:
                validate_document(value, schemas[value["schema"]] + ".schema.json")
            else:
                assert value["schema"] == "comparison-groups/1"
            shared.append(path)
        shared.append(directory / "compare_report.html")
    for path in shared:
        text = path.read_text()
        for sentinel in PRIVATE:
            assert sentinel not in text, (path, sentinel)
        assert str(tmp_path) not in text
    assert len(shared) > 30

    replica = tmp_path / "replica"
    shutil.copytree(confirmation, replica)
    for phase in ("E0", "E1", "E2"):
        shutil.rmtree(tmp_path / phase)
    shutil.rmtree(registry)
    shutil.rmtree(tmp_path / "runs")
    assert recompute_comparison(replica) == confirmed
    monkeypatch.chdir(replica)
    assert recompute_comparison(replica) == confirmed


@pytest.fixture
def reference(tmp_path):
    return build_snapshot(native_run(tmp_path / "template"))


@pytest.mark.parametrize("fault,verdict,gate", [
    ("four_errors", "quality_regression", "quality"),
    ("continuous_drop", "quality_regression", "quality"),
    ("missing_recall", "inconclusive", "missing_required_metrics"),
    ("nine_failures", "regressed", "system_failure_rate"),
    ("state_digest", "inconclusive", "unverified_controls"),
    ("judge", "incomparable", "fixed_conditions_mismatch"),
    ("resources", "incomparable", "fixed_conditions_mismatch"),
    ("hardware", "incomparable", "hardware_facts_mismatch"),
    ("late_policy", "inconclusive", "policy_not_predeclared"),
])
def test_rejected_discovery_never_mutates_registry(tmp_path, reference, fault, verdict, gate):
    template = reference
    if fault == "continuous_drop":
        template = build_snapshot(native_run(tmp_path / "beam", "beam"))
    base = cohort(template, "base", score=1 if fault == "four_errors" else .9)
    candidate = cohort(template, "candidate", score=.96 if fault == "four_errors" else .9, latency=80)
    if fault == "continuous_drop":
        def continuous(s, scores):
            s["quality"].update(cases={f"case-{i}": x for i, x in enumerate(scores)},
                groups={f"case-{i}": dict(sample="sample", category="category") for i in range(10)},
                case_total=10, case_graded=10, primary_score=.5 if scores[0] == .5 else .459)
        base = change(base, lambda s: continuous(s, [.5] * 10))
        candidate = change(candidate, lambda s: continuous(s, [.51] * 9 + [0]))
    elif fault == "missing_recall":
        def missing(s):
            metric = s["performance"]["metrics"].pop("step:memory:recall")
            s["performance"]["metrics"]["step:memory:ingest"] = metric
        candidate = change(candidate, missing)
    elif fault == "nine_failures":
        candidate = cohort(template, "candidate", latency=80, count=1)
        attempts = list(candidate.attempts)
        for i in range(1, 10):
            attempts.append({**attempts[0], "run_id": f"failed-{i}", "round": i + 1,
                             "status": "failed", "failure_kind": "system_failure",
                             "reason": "state_preparation_failed",
                             "preparation": dict(state_verified=False, state_digest=None)})
        candidate = replace(candidate, attempts=tuple(attempts), planned_count=10)
    elif fault == "state_digest":
        candidate = replace(candidate, attempts=tuple({**a, "preparation": dict(state_verified=True, state_digest="b" * 64)} for a in candidate.attempts))
    elif fault in ("judge", "resources"):
        def drift(s):
            if fault == "judge":
                s["protocol"]["quality"]["judge"]["model_id"] = "other-model"
            else:
                s["protocol"]["resource_limits"]["memory"]["cpus"] = 8
            s["fingerprint"]["workload"]["protocol_sha256"] = sha256_json(s["protocol"])
        candidate = change(candidate, drift)
    elif fault == "hardware":
        candidate = change(candidate, lambda s: s["hardware"]["facts"].update(logical_cpus=128))
    elif fault == "late_policy":
        candidate = change(candidate, lambda s: s["execution"].update(declared_policy_sha256="b" * 64))
    initial = manifest(tmp_path / "E0", base)
    registry = tmp_path / "baselines"
    baseline, = force_promote([initial], cwd=tmp_path, directory=registry, reason="reference")
    before = baseline.read_bytes()
    source = manifest(tmp_path / "E1", candidate, repeat=10 if fault == "nine_failures" else 3,
                      suite_rows=[] if fault == "nine_failures" else None)
    # Protocol drift changes the registry key. Explicit E0/E1 comparison exposes
    # its precise incompatibility instead of looking up a different baseline.
    drifted_key = fault in ("judge", "resources")
    comparison = run_compare([initial] if drifted_key else [], [source], cwd=tmp_path,
                             options=CompareOptions(), against_baseline=not drifted_key,
                             baseline_dir=None if drifted_key else registry)
    row = read(comparison / "compare.json")["combinations"]["combo"]
    assert row["verdict"] == verdict
    if gate == "quality":
        assert row["quality_gate"]["state"] == "regressed"
        assert row["quality_gate"]["delta_quality"] == pytest.approx(-.04 if fault == "four_errors" else -.041)
        if fault == "four_errors":
            from memory_bench_platform.flywheel.stats import exact_mcnemar_worse
            assert exact_mcnemar_worse(base.inputs[0].snapshot["quality"]["cases"],
                                      candidate.inputs[0].snapshot["quality"]["cases"])["p_value"] == .0625
    else:
        assert gate in json.dumps(row)
    if fault == "nine_failures":
        assert row["reliability_gate"]["candidate"] == dict(planned=10, attempted=10, completed=1,
            system_failures=9, harness_failures=0, unknown_failures=0)
    with pytest.raises(ValueError):
        promote_compare(comparison, directory=registry, combination=None, reason="must not promote")
    assert baseline.read_bytes() == before


def test_confirmation_rejects_reused_discovery_candidates(tmp_path, reference):
    from test_flywheel_cli import fresh

    initial = manifest(tmp_path / "E0", cohort(reference, "base"))
    registry = tmp_path / "baselines"
    baseline, = force_promote([initial], cwd=tmp_path, directory=registry, reason="reference")
    source = manifest(tmp_path / "E1", cohort(reference, "candidate", latency=80))
    discovery = run_compare([], [source], cwd=tmp_path, options=CompareOptions(), against_baseline=True, baseline_dir=registry)
    before = baseline.read_bytes()
    assert read(discovery / "compare.json")["total_verdict"] == "improved"
    # Time-compliant E2 intentionally reuses E1 IDs, isolating the identity gate.
    reused = manifest(tmp_path / "E2", fresh(tmp_path, reference, discovery, prefix="candidate"))
    with pytest.raises(ValueError, match="^confirmation_reused_run$"):
        run_compare([], [reused], cwd=tmp_path, options=CompareOptions(), confirm_of=discovery)
    assert baseline.read_bytes() == before


@pytest.mark.parametrize("fault", ["quality", "late_policy"])
def test_passing_discovery_cannot_hide_a_failed_confirmation(tmp_path, reference, fault):
    from test_flywheel_cli import fresh

    initial = manifest(tmp_path / "E0", cohort(reference, "base"))
    registry = tmp_path / "baselines"
    baseline, = force_promote([initial], cwd=tmp_path, directory=registry, reason="reference")
    source = manifest(tmp_path / "E1", cohort(reference, "candidate", latency=80))
    discovery = run_compare([], [source], cwd=tmp_path, options=CompareOptions(), against_baseline=True, baseline_dir=registry)
    assert read(discovery / "compare.json")["total_verdict"] == "improved"
    candidate = fresh(tmp_path, reference, discovery)
    if fault == "quality":
        def regression(s):
            s["quality"]["cases"].update({f"case-{i}": 0 for i in range(86, 90)})
            s["quality"]["primary_score"] = .86
        candidate = change(candidate, regression)
    else:
        candidate = change(candidate, lambda s: s["execution"].update(declared_policy_sha256="b" * 64))
    source = manifest(tmp_path / "E2", candidate)
    before = baseline.read_bytes()
    if fault == "late_policy":
        with pytest.raises(ValueError, match="confirmation_policy_mismatch"):
            run_compare([], [source], cwd=tmp_path, options=CompareOptions(), confirm_of=discovery)
        assert baseline.read_bytes() == before
        return
    confirmation = run_compare([], [source], cwd=tmp_path, options=CompareOptions(), confirm_of=discovery)
    row = read(confirmation / "compare.json")["combinations"]["combo"]
    assert row["verdict"] == "quality_regression"
    with pytest.raises(ValueError):
        promote_compare(confirmation, directory=registry, combination=None, reason="reject failed confirmation")
    assert baseline.read_bytes() == before
