"""Single-run conclusions preserve evidence without copying business text."""

import hashlib
import json

import pytest

from flywheel_fixtures import native_run, put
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
    run = native_run(tmp_path)
    put(
        run,
        "reports/profiling_analysis.json",
        {
            "schema": "profiling-analysis/1",
            "trace": {"validity": "valid"},
            "bottleneck_candidates": [
                {
                    "operation": "search",
                    "stage": "vector_search",
                    "stage_p95_ms": 80.0,
                    "client_p95_ms": 100.0,
                    "confidence": confidence,
                    "detail": "secret answer sk-private",
                    "next_experiment": "https://private.example",
                    "target": "private-host",
                }
            ],
        },
    )
    snapshot = write_snapshot(run)
    result = build_run_findings(run, snapshot)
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
    text = canonical_json(result)
    for private in (
        "secret",
        "sk-private",
        "private.example",
        "private-host",
        "private answer",
    ):
        assert private not in text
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


def test_ids_are_stable_when_candidates_reorder_and_duplicates_merge(tmp_path):
    run = native_run(tmp_path)
    first = dict(
        operation="search",
        stage="vector_search",
        stage_p95_ms=80,
        client_p95_ms=100,
        confidence="supported",
    )
    second = dict(
        operation="add",
        stage="extract_llm",
        stage_p95_ms=90,
        client_p95_ms=100,
        confidence="hypothesis",
    )
    snapshot = write_snapshot(run)

    def build(rows):
        put(
            run,
            "reports/profiling_analysis.json",
            {
                "schema": "profiling-analysis/1",
                "trace": {"validity": "valid"},
                "bottleneck_candidates": rows,
            },
        )
        return build_run_findings(run, snapshot)

    a, b = build([first, second]), build([second, first, first])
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
                    stage="private-customer-token",
                    stage_p95_ms=80,
                    client_p95_ms=100,
                    confidence="supported",
                )
            ],
        },
    )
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
    run = native_run(tmp_path)
    snapshot = write_snapshot(run)
    snapshot["quality"].update(
        capability="performance_only", primary_score=None, evaluation_coverage=None
    )
    put(run, "reports/metric_snapshot.json", snapshot)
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
