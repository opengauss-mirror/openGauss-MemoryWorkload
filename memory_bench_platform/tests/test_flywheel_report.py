"""Comparison HTML exposes gates and uncertainty without unescaped archive text."""

from copy import deepcopy
import pytest

from test_flywheel_cli import discovery, read


@pytest.mark.parametrize(
    "latency,verdict", [(80, "improved"), (105, "inconclusive"), (120, "regressed")]
)
def test_compare_html_shows_all_gate_evidence_and_limits(tmp_path, latency, verdict):
    directory, _ = discovery(tmp_path, latency=latency)
    result = read(directory / "compare.json")
    assert result["total_verdict"] == verdict
    page = (directory / "compare_report.html").read_text()
    for text in (
        "discovery",
        verdict,
        "单侧",
        "双侧",
        "95%",
        "quality",
        "reliability",
        "required",
        "guardrail",
        "planned",
        "attempted",
        "completed",
        "system_failures",
        "harness_failures",
        "unknown_failures",
        "退化",
        "逐指标",
        "compare.json",
    ):
        assert text in page, text
    assert "三次即统计显著" not in page


def test_compare_html_escapes_archive_values(tmp_path):
    from memory_bench_platform.flywheel.report import render_compare_html

    directory, _ = discovery(tmp_path)
    result = read(directory / "compare.json")
    findings = read(directory / "findings.json")
    result["combinations"]["combo"]["variant_diff"] = [
        dict(
            field="/image_ids/memory",
            baseline="<img src=x onerror=alert(1)>",
            candidate=None,
        )
    ]
    findings["findings"][0]["next_experiment"] = "<script>alert(1)</script>"
    page = render_compare_html(result, findings)
    assert "<script>" not in page and "<img src=x" not in page
    assert "&lt;script&gt;" in page and "&lt;img" in page


def test_mixed_report_preserves_improvement_and_regression_metrics(tmp_path):
    from flywheel_fixtures import native_run
    from test_flywheel_compare import cohort, change, manifest
    from memory_bench_platform.flywheel.compare import CompareOptions, run_compare
    from memory_bench_platform.flywheel.snapshot import build_snapshot

    option = CompareOptions(
        primary_metrics=("step:memory:ingest.p95_ms",),
        required_metrics=("step:memory:ingest.p95_ms", "step:memory:recall.p95_ms"),
    )
    template = build_snapshot(native_run(tmp_path / "template"))

    def ingest(s, latency):
        metric = deepcopy(s["performance"]["metrics"]["step:memory:recall"])
        metric.update(
            samples_ms=[latency], p50_ms=latency, p95_ms=latency, p99_ms=latency
        )
        s["performance"]["metrics"]["step:memory:ingest"] = metric

    a = change(cohort(template, "b", policy=option.policy()), lambda s: ingest(s, 100))
    b = change(
        cohort(template, "c", latency=120, policy=option.policy()),
        lambda s: ingest(s, 80),
    )
    directory = run_compare(
        [manifest(tmp_path / "a", a)],
        [manifest(tmp_path / "b", b)],
        cwd=tmp_path,
        options=CompareOptions(),
    )
    result = read(directory / "compare.json")
    assert result["total_verdict"] == "mixed"
    page = (directory / "compare_report.html").read_text()
    assert (
        "mixed" in page
        and "step:memory:ingest" in page
        and "step:memory:recall" in page
    )
    assert not any(
        r["kind"] == "improvement"
        for r in read(directory / "findings.json")["findings"]
    )


def test_p50_observation_does_not_inherit_p95_gate(tmp_path):
    from memory_bench_platform.flywheel.report import render_compare_html
    import re

    directory, _ = discovery(tmp_path)
    result = read(directory / "compare.json")
    metric = result["combinations"]["combo"]["metrics"]["step:memory:recall"]
    metric["p50_ms"].update(baseline=50, candidate=60, delta_rel=0.2, ci95=[0.1, 0.3])
    page = render_compare_html(result, read(directory / "findings.json"))
    (row,) = [r for r in re.findall(r"<tr>.*?</tr>", page) if ">p50_ms<" in r]
    assert "improved" not in row and "passed" not in row
    (row,) = [r for r in re.findall(r"<tr>.*?</tr>", page) if ">p95_ms<" in r]
    assert "improved" in row and "passed" in row
