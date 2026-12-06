"""Single-run conclusions preserve evidence without copying business text."""

import hashlib
import json

import pytest

from flywheel_fixtures import native_run, profiled_run, put
from memory_bench_platform.flywheel.findings import build_run_findings
from memory_bench_platform.flywheel.report import (
    render_run_findings_html,
    render_run_findings_markdown,
)
from memory_bench_platform.flywheel.schema import canonical_json, validate_document
from memory_bench_platform.flywheel.snapshot import write_snapshot


def _read(run, path):
    return json.loads((run / path).read_text())


def _assert_evidence(run, document):
    validate_document(document, "findings.schema.json")
    for finding in document["findings"]:
        for evidence in finding["evidence"]:
            path = run / evidence["path"]
            assert path.is_file() and path.resolve().is_relative_to(run.resolve())
            value = json.loads(path.read_text())
            for part in evidence["pointer"].split("/")[1:]:
                key = part.replace("~1", "/").replace("~0", "~")
                value = value[int(key)] if isinstance(value, list) else value[key]
        expected = hashlib.sha256(
            (finding["kind"] + "|" + canonical_json(finding["subject"])).encode()
        ).hexdigest()[:16]
        assert finding["id"] == expected
        assert finding["suggested_change"] is None


@pytest.mark.parametrize("confidence", ["supported", "hypothesis"])
def test_bottleneck_inherits_confidence_and_only_controlled_fields(
    tmp_path, confidence
):
    run = profiled_run(tmp_path, confidence=confidence)
    result = build_run_findings(run, write_snapshot(run))
    (row,) = [f for f in result["findings"] if f["kind"] == "bottleneck_candidate"]
    assert row["subject"] == dict(
        combination="combo",
        target="memory",
        phase="recall",
        stage="vector_search",
        metric="p95_ms",
    )
    assert row["confidence"] == confidence
    assert row["observation"] == dict(
        baseline=None, candidate=80.0, delta_rel=None, ci95=None, unit="ms"
    )
    assert row["evidence"] == [
        {
            "path": "reports/profiling_analysis.json",
            "pointer": "/bottleneck_candidates/0",
        }
    ]
    for private in (
        "secret",
        "sk-private",
        "private.example",
        "private-host",
        "private answer",
    ):
        assert private not in canonical_json(result)
    _assert_evidence(run, result)


@pytest.mark.parametrize(
    "gap", ["extractor", "protocol", "trace", "coverage", "score", "validity"]
)
def test_missing_evidence_produces_resolvable_data_gap(tmp_path, gap):
    run = native_run(tmp_path)
    snapshot = write_snapshot(run)
    if gap == "extractor":
        snapshot["extractors"][0].update(state="failed", reason="extractor_failed")
    elif gap == "protocol":
        snapshot["protocol"] = None
    elif gap == "trace":
        put(
            run,
            "reports/profiling_analysis.json",
            {
                "schema": "profiling-analysis/1",
                "trace": {"validity": "invalid"},
                "bottleneck_candidates": [],
            },
        )
    elif gap == "coverage":
        snapshot["quality"]["evaluation_coverage"] = 0.94
    elif gap == "score":
        snapshot["quality"].update(capability="unknown", primary_score=None)
    else:
        snapshot["validity"].update(valid=False, excluded_reason="run_invalid")
    put(run, "reports/metric_snapshot.json", snapshot)
    result = build_run_findings(run, snapshot)
    targets = {
        f["subject"]["target"] for f in result["findings"] if f["kind"] == "data_gap"
    }
    assert {
        "extractor": "protocol",
        "protocol": "protocol",
        "trace": "trace",
        "coverage": "quality",
        "score": "quality",
        "validity": "validity",
    }[gap] in targets
    _assert_evidence(run, result)


def test_incomplete_quality_above_notice_threshold_is_still_a_gap(tmp_path):
    run = native_run(tmp_path)
    snapshot = write_snapshot(run)
    snapshot["quality"]["evaluation_coverage"] = 0.99
    put(run, "reports/metric_snapshot.json", snapshot)
    result = build_run_findings(run, snapshot)
    assert any(
        f["subject"]["target"] == "quality"
        and f["subject"]["metric"] == "evaluation_coverage"
        for f in result["findings"]
    )
    assert not any(
        f["kind"] in ("improvement", "regression", "quality_regression")
        for f in result["findings"]
    )


def test_ids_are_stable_when_raw_evidence_reorders_and_duplicates_merge(tmp_path):
    from memory_bench_platform.profiling_analysis import analyze_profiling_archive

    run = profiled_run(tmp_path)
    client = json.loads((run / "profiling_client_events.jsonl").read_text())
    (run / "profiling_client_events.jsonl").write_text(
        json.dumps(client)
        + "\n"
        + json.dumps({**client, "request_id": "request-2"})
        + "\n"
    )
    stage_map = _read(run, "profiling/stage_map.json")
    stage_map["stages"]["leaf2"] = dict(
        category="rerank", role="leaf", operation="search"
    )
    put(run, "profiling/stage_map.json", stage_map)
    span = json.loads((run / "profiling/perf_trace_events.jsonl").read_text())
    second = {
        **span,
        "request_id": "request-2",
        "span_id": "span-2",
        "stage": "leaf2",
        "duration_ms": 90,
    }

    def build(spans):
        (run / "profiling/perf_trace_events.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in spans)
        )
        (run / "reports/profiling_analysis.json").unlink()
        analyze_profiling_archive(run)
        return build_run_findings(run, write_snapshot(run))

    a, b = build([span, second]), build([second, span, span])
    assert len([f for f in a["findings"] if f["kind"] == "bottleneck_candidate"]) == 2
    assert [f["id"] for f in a["findings"]] == [f["id"] for f in b["findings"]]
    assert len({f["id"] for f in b["findings"]}) == len(b["findings"])
    _assert_evidence(run, b)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, True, "private text"])
def test_bad_bottleneck_numeric_value_is_not_published(tmp_path, bad):
    run = native_run(tmp_path)
    put(
        run,
        "reports/profiling_analysis.json",
        {
            "schema": "profiling-analysis/1",
            "trace": {"validity": "valid"},
            "bottleneck_candidates": [
                dict(
                    operation="search",
                    stage="vector_search",
                    stage_p95_ms=bad,
                    client_p95_ms=100,
                    confidence="supported",
                )
            ],
        },
    )
    result = build_run_findings(run, write_snapshot(run))
    assert not any(f["kind"] == "bottleneck_candidate" for f in result["findings"])
    assert any(f["subject"]["target"] == "profiling" for f in result["findings"])
    _assert_evidence(run, result)


def test_unknown_stage_is_anonymized_even_if_identifier_shaped(tmp_path):
    run = profiled_run(tmp_path, stage="private-customer-token")
    result = build_run_findings(run, write_snapshot(run))
    (row,) = [f for f in result["findings"] if f["kind"] == "bottleneck_candidate"]
    assert row["subject"]["stage"].startswith("sha256-")
    assert "private-customer-token" not in canonical_json(result)


def test_external_timing_is_not_promoted_to_performance_findings(tmp_path):
    run = native_run(tmp_path)
    put(run, "records/steps.json", [])
    put(run, "records/step_results.json", [])
    put(
        run,
        "reports/timing_report.json",
        {"duration_distributions": {"recall": {"p95_ms": 10}}},
    )
    result = build_run_findings(run, write_snapshot(run))
    assert not any(f["kind"] == "bottleneck_candidate" for f in result["findings"])
    assert any(f["kind"] == "data_gap" for f in result["findings"])


def test_rendered_conclusions_include_limits_and_link_evidence(tmp_path):
    run = native_run(tmp_path)
    result = build_run_findings(run, write_snapshot(run))
    markdown, page = render_run_findings_markdown(result), render_run_findings_html(
        result
    )
    assert markdown.count("## 结论") == 1
    assert page.count('id="run-findings"') == 1
    assert "单次运行" in markdown and "单次运行" in page
    assert "metric_snapshot.json" in markdown and "metric_snapshot.json" in page
    assert 'href="./metric_snapshot.json#' in page
    assert 'href="reports/metric_snapshot.json' not in page


def test_renderers_escape_untrusted_html_and_markdown(tmp_path):
    run = native_run(tmp_path)
    result = build_run_findings(run, write_snapshot(run))
    result["findings"][0][
        "next_experiment"
    ] = "<script>alert(1)</script> [click](https://private.example)"
    assert "<script>" not in render_run_findings_html(result)
    assert "<script>" not in render_run_findings_markdown(result)
    assert "[click](https://private.example)" not in render_run_findings_markdown(
        result
    )


@pytest.mark.parametrize("candidate", [None, [], {"operation": []}, {"operation": {}}])
def test_malformed_candidate_is_a_data_gap_instead_of_breaking_findings(
    tmp_path, candidate
):
    run = native_run(tmp_path)
    put(
        run,
        "reports/profiling_analysis.json",
        {"trace": {"validity": "valid"}, "bottleneck_candidates": [candidate]},
    )
    result = build_run_findings(run, write_snapshot(run))
    assert any(f["subject"]["target"] == "profiling" for f in result["findings"])
    _assert_evidence(run, result)


def test_missing_extractor_status_is_explicit(tmp_path):
    run = native_run(tmp_path)
    snapshot = write_snapshot(run)
    snapshot["extractors"] = []
    put(run, "reports/metric_snapshot.json", snapshot)
    result = build_run_findings(run, snapshot)
    assert {"quality", "protocol", "profiling"} <= {
        f["subject"]["target"] for f in result["findings"]
    }
    _assert_evidence(run, result)


def test_unpersisted_snapshot_does_not_publish_unresolvable_pointers(tmp_path):
    run = native_run(tmp_path)
    snapshot = write_snapshot(run)
    (run / "reports/metric_snapshot.json").unlink()
    result = build_run_findings(run, snapshot)
    assert {f["subject"]["target"] for f in result["findings"]} == {"snapshot"}
    _assert_evidence(run, result)


def test_performance_only_does_not_require_a_quality_score(tmp_path):
    from test_flywheel_snapshot import performance_only_context

    run = native_run(tmp_path)
    performance_only_context(run)
    put(
        run,
        "reports/correctness_checks.json",
        [dict(id="check", state="passed", observed=1.0, reason=None)],
    )
    snapshot = write_snapshot(run)
    assert snapshot["quality"]["primary_score"] is None
    result = build_run_findings(run, snapshot)
    assert not any(f["subject"]["target"] == "quality" for f in result["findings"])
    _assert_evidence(run, result)


def test_findings_ignore_profile_symlink_outside_archive(tmp_path):
    run = native_run(tmp_path)
    outside = tmp_path / "private.json"
    outside.write_text(
        json.dumps(
            {
                "trace": {"validity": "valid"},
                "bottleneck_candidates": [
                    dict(
                        operation="search",
                        stage="vector_search",
                        stage_p95_ms=80,
                        client_p95_ms=100,
                        confidence="supported",
                    )
                ],
            }
        )
    )
    (run / "reports/profiling_analysis.json").symlink_to(outside)
    result = build_run_findings(run, write_snapshot(run))
    assert not any(f["kind"] == "bottleneck_candidate" for f in result["findings"])
    _assert_evidence(run, result)


def test_conflicting_duplicate_candidates_do_not_publish_arbitrary_observation(
    tmp_path,
):
    run = native_run(tmp_path)
    first = dict(
        operation="search",
        stage="vector_search",
        stage_p95_ms=80,
        client_p95_ms=100,
        confidence="supported",
    )
    put(
        run,
        "reports/profiling_analysis.json",
        {
            "trace": {"validity": "valid"},
            "bottleneck_candidates": [first, {**first, "stage_p95_ms": 90}],
        },
    )
    result = build_run_findings(run, write_snapshot(run))
    assert not any(f["kind"] == "bottleneck_candidate" for f in result["findings"])
    assert any(
        f["kind"] == "data_gap" and f["subject"]["target"] == "profiling"
        for f in result["findings"]
    )
    _assert_evidence(run, result)


def test_findings_refresh_replaces_symlink_without_overwriting_external_file(tmp_path):
    from memory_bench_platform.flywheel.findings import write_run_findings

    run = native_run(tmp_path)
    outside = tmp_path / "protected.json"
    outside.write_text('{"private":"keep"}')
    output = run / "reports/findings.json"
    output.symlink_to(outside)
    result = write_run_findings(run)
    assert outside.read_text() == '{"private":"keep"}'
    assert not output.is_symlink()
    assert json.loads(output.read_text()) == result


def test_foreign_profiling_run_does_not_publish_its_supported_candidate(tmp_path):
    run = native_run(tmp_path)
    put(
        run,
        "reports/profiling_analysis.json",
        {
            "run_id": "other-run",
            "trace": {"validity": "valid"},
            "bottleneck_candidates": [
                dict(
                    operation="search",
                    stage="vector_search",
                    stage_p95_ms=80,
                    client_p95_ms=100,
                    confidence="supported",
                )
            ],
        },
    )
    result = build_run_findings(run, write_snapshot(run))
    assert not any(f["kind"] == "bottleneck_candidate" for f in result["findings"])
    assert any(
        {"path": "reports/profiling_analysis.json", "pointer": "/run_id"}
        in f["evidence"]
        for f in result["findings"]
    )
    _assert_evidence(run, result)


def test_no_findings_without_any_resolvable_root_evidence(tmp_path):
    with pytest.raises(ValueError, match="findings_evidence_unavailable"):
        build_run_findings(tmp_path, {})


def test_noncanonical_combination_cannot_leak_endpoint(tmp_path):
    run = native_run(tmp_path)
    context = _read(run, "records/deployment_context.json")
    context["combination"] = "private.example:8443"
    put(run, "records/deployment_context.json", context)
    result = build_run_findings(run, write_snapshot(run))
    for text in (
        canonical_json(result),
        render_run_findings_html(result),
        render_run_findings_markdown(result),
    ):
        assert "private.example" not in text


def test_builder_failure_clears_previous_findings_with_stale_evidence(
    tmp_path, monkeypatch
):
    from memory_bench_platform.flywheel import findings

    run = native_run(tmp_path)
    findings.write_run_findings(run)
    assert (run / "reports/findings.json").exists()

    def fail(*args, **kwargs):
        raise RuntimeError("private exception")

    monkeypatch.setattr(findings, "build_run_findings", fail)
    with pytest.raises(RuntimeError):
        findings.write_run_findings(run)
    assert not (run / "reports/findings.json").exists()


@pytest.mark.parametrize("state", ["failed", "unavailable", "missing"])
def test_performance_only_correctness_gap_is_reported_with_real_evidence(
    tmp_path, state
):
    from test_flywheel_snapshot import performance_only_context

    run = native_run(tmp_path)
    performance_only_context(run)
    if state != "missing":
        put(
            run,
            "reports/correctness_checks.json",
            [
                dict(
                    id="check",
                    state=state,
                    observed=0.5 if state == "failed" else None,
                    reason=None if state == "failed" else "check_not_executed",
                )
            ],
        )
    snapshot = write_snapshot(run)
    assert snapshot["quality"]["capability"] == "performance_only"
    assert snapshot["validity"]["valid"] is True
    result = build_run_findings(run, snapshot)
    gaps = [f for f in result["findings"] if f["subject"]["target"] == "quality"]
    assert gaps
    assert any(
        e["pointer"] == "/quality/correctness_checks/0"
        for f in gaps
        for e in f["evidence"]
    )
    _assert_evidence(run, result)


def test_snapshot_cleanup_error_also_invalidates_old_findings(tmp_path):
    from memory_bench_platform.flywheel.findings import write_run_findings

    run = native_run(tmp_path)
    write_run_findings(run)
    snapshot_path = run / "reports/metric_snapshot.json"
    snapshot_path.unlink()
    snapshot_path.mkdir()
    with pytest.raises(OSError):
        write_run_findings(run)
    assert not (run / "reports/findings.json").exists()
    assert snapshot_path.is_dir()  # Never recursively remove an unexpected directory.


@pytest.mark.parametrize(
    "name",
    [
        "phase_events.jsonl",
        "profiling/perf_trace_events.jsonl",
        "profiling_client_events.jsonl",
    ],
)
def test_profile_verification_does_not_follow_evidence_outside_archive(tmp_path, name):
    run = profiled_run(tmp_path)
    path = run / name
    outside = tmp_path / "outside.jsonl"
    outside.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(outside)
    result = build_run_findings(run, write_snapshot(run))
    assert not any(f["kind"] == "bottleneck_candidate" for f in result["findings"])
    _assert_evidence(run, result)


def test_findings_verification_leaves_all_archived_files_untouched(tmp_path):
    run = profiled_run(tmp_path)
    snapshot = write_snapshot(run)

    def files():
        return {
            p.relative_to(run): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in run.rglob("*")
            if p.is_file()
        }

    before = files()
    result = build_run_findings(run, snapshot)
    assert any(f["kind"] == "bottleneck_candidate" for f in result["findings"])
    assert files() == before


@pytest.mark.parametrize(
    "latency,score,kind",
    [
        (80, 0.9, "improvement"),
        (120, 0.9, "regression"),
        (80, 0.86, "quality_regression"),
        (105, 0.9, "data_gap"),
    ],
)
def test_compare_findings_follow_gates_and_use_local_evidence(
    tmp_path, latency, score, kind
):
    from test_flywheel_cli import discovery, read, assert_evidence

    directory, _ = discovery(tmp_path, latency=latency, score=score)
    findings = read(directory / "findings.json")
    assert findings["scope"] == "compare" and findings["role"] == "discovery"
    assert kind in {row["kind"] for row in findings["findings"]}
    if kind != "improvement":
        assert "improvement" not in {row["kind"] for row in findings["findings"]}
    assert_evidence(directory, findings)


def test_compare_findings_never_upgrade_by_repeat_count_alone(tmp_path):
    from test_flywheel_cli import discovery, read
    from memory_bench_platform.flywheel.findings import build_compare_findings

    directory, _ = discovery(tmp_path)
    result = read(directory / "compare.json")
    row = result["combinations"]["combo"]
    row["quality_gate"]["state"] = "inconclusive"
    findings = build_compare_findings(result, candidate_findings=[])
    assert not any(f["kind"] == "improvement" for f in findings["findings"])
    assert any(f["kind"] == "data_gap" for f in findings["findings"])


def test_compare_archives_verified_single_run_bottleneck_evidence(tmp_path):
    import shutil
    from flywheel_fixtures import profiled_run
    from test_flywheel_cli import pair, read, assert_evidence
    from memory_bench_platform.flywheel.compare import (
        run_compare,
        recompute_comparison,
        CompareOptions,
    )
    from memory_bench_platform.flywheel.snapshot import write_snapshot
    from memory_bench_platform.flywheel.schema import write_document

    baseline, _, _ = pair(tmp_path)
    run = profiled_run(tmp_path / "profiled")
    snapshot = write_snapshot(run)
    source = build_run_findings(run, snapshot)
    assert any(row["kind"] == "bottleneck_candidate" for row in source["findings"])
    write_document(run / "reports/findings.json", source, "findings.schema.json")
    directory = run_compare([baseline], [run], cwd=tmp_path, options=CompareOptions())
    doc = read(directory / "compare.json")
    findings = read(directory / "findings.json")
    candidates = [
        row for row in findings["findings"] if row["kind"] == "bottleneck_candidate"
    ]
    assert candidates and all(
        ref["path"].startswith("inputs/evidence/")
        for row in candidates
        for ref in row["evidence"]
    )
    assert_evidence(directory, findings)
    shutil.rmtree(run)
    assert recompute_comparison(directory) == doc


def test_duplicate_bottlenecks_merge_conservatively_and_independently_of_order(
    tmp_path,
):
    from copy import deepcopy
    import hashlib
    from test_flywheel_cli import discovery, read
    from memory_bench_platform.flywheel.findings import build_compare_findings
    from memory_bench_platform.flywheel.schema import canonical_json, sha256_json

    directory, _ = discovery(tmp_path)
    result = read(directory / "compare.json")
    documents = []
    for ref, value, confidence in zip(
        result["inputs"]["candidate"], [4, 40], ["supported", "hypothesis"]
    ):
        document = dict(
            schema="findings/1",
            scope="run",
            role=None,
            source=dict(run_ids=[ref["run_id"]], compare_id=None),
            findings=[
                dict(
                    id="a" * 16,
                    kind="bottleneck_candidate",
                    subject=dict(
                        combination="combo",
                        target="memory",
                        phase="recall",
                        stage="vector_search",
                        metric="p95_ms",
                    ),
                    observation=dict(
                        baseline=None,
                        candidate=value,
                        delta_rel=None,
                        ci95=None,
                        unit="ms",
                    ),
                    evidence=[
                        dict(
                            path="reports/profiling_analysis.json",
                            pointer="/bottleneck_candidates/0",
                        )
                    ],
                    confidence=confidence,
                    next_experiment="复测。",
                    suggested_change=None,
                )
            ],
        )
        path = "inputs/evidence/" + sha256_json(document) + ".json"
        result["inputs"]["evidence"].append(
            dict(
                path=path,
                sha256=hashlib.sha256(
                    (canonical_json(document) + "\n").encode()
                ).hexdigest(),
            )
        )
        documents.append(document)
    a = build_compare_findings(result, candidate_findings=documents)
    b = build_compare_findings(result, candidate_findings=list(reversed(documents)))
    assert a == b
    (row,) = [r for r in a["findings"] if r["kind"] == "bottleneck_candidate"]
    assert row["observation"]["candidate"] is None
    assert row["confidence"] == "hypothesis" and len(row["evidence"]) == 2
