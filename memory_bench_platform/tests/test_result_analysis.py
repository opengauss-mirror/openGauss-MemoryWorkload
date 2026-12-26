import json
from pathlib import Path

import pytest

from memory_bench_platform.cli import main
from memory_bench_platform.result_analysis import analyze_run, classify_failure


def _build_minimal_run(run_dir: Path) -> None:
    (run_dir / "reports").mkdir(parents=True)
    (run_dir / "artifacts" / "monitor").mkdir(parents=True)
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "source_id": "locomo:official_small",
                "source_kind": "external_benchmark_runner",
                "agent_id": "openclaw",
                "status": "failed",
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "reports" / "summary.json").write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "status": "failed",
                "case_total": 2,
                "case_passed": 1,
                "case_failed": 1,
                "category_summary": {"1": {"correct": 0, "total": 1, "accuracy": 0.0}},
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "reports" / "case_results.json").write_text(
        json.dumps(
            [
                {
                    "case_id": "conv-1-q1",
                    "question": "When did Alice join the support group?",
                    "expected_answer": "March 12",
                    "response": "There is no mention of that in the memory.",
                    "category": "1",
                    "passed": False,
                },
                {
                    "case_id": "conv-1-q2",
                    "question": "Where did Alice go?",
                    "expected_answer": "Paris",
                    "response": "Paris",
                    "category": "1",
                    "passed": True,
                },
            ]
        ),
        encoding="utf-8",
    )
    (run_dir / "artifacts" / "monitor" / "cpu_status.csv").write_text(
        "timestamp,summary_util_user,summary_util_sys,summary_util_idle\n"
        "1,10.0,5.0,85.0\n"
        "2,20.0,7.0,73.0\n",
        encoding="utf-8",
    )
    (run_dir / "artifacts" / "monitor" / "mem_status.csv").write_text(
        "timestamp,mem_free_mb,mem_used_mb\n"
        "1,1000.0,2000.0\n"
        "2,900.0,2100.0\n",
        encoding="utf-8",
    )
    (run_dir / "artifacts" / "monitor" / "disk_status.csv").write_text(
        "timestamp,read_bw_mb,write_bw_mb,disk_bw_mb,disk_free_mb\n"
        "1,1.0,2.0,3.0,50000.0\n"
        "2,2.0,3.0,5.0,49990.0\n",
        encoding="utf-8",
    )
    (run_dir / "artifacts" / "monitor" / "net_status.csv").write_text(
        "timestamp,recv_pcks_rate,sent_pcks_rate,recv_bytes_rate,sent_bytes_rate\n"
        "1,10.0,5.0,1000.0,800.0\n"
        "2,12.0,6.0,1200.0,900.0\n",
        encoding="utf-8",
    )


def _write_master_log(run_dir: Path, text: str) -> None:
    remote_logs = run_dir / "external_artifacts" / "official_small" / "remote_logs"
    remote_logs.mkdir(parents=True, exist_ok=True)
    (remote_logs / f"{run_dir.name}.master.log").write_text(text, encoding="utf-8")


def _add_skipped_profile(run_dir: Path) -> None:
    (run_dir / "profiling").mkdir()
    (run_dir / "target_registry.json").write_text(json.dumps({"schema": "target-registry/1",
        "targets": [{"target_id": "memory-i", "physical_instance_id": "i"}]}))
    (run_dir / "phase_events.jsonl").write_text(json.dumps({
        "schema": "phase-event/1", "run_id": run_dir.name, "target_id": "memory-i", "phase_id": "ingest",
        "start_utc": "2026-01-01T00:00:00+00:00", "end_utc": "2026-01-01T00:00:01+00:00",
        "start_monotonic_ns": 1, "end_monotonic_ns": 1000000001,
        "state": "completed", "request_count": 0, "warmup": False}) + "\n")
    (run_dir / "profiling" / "collector_status.json").write_text(json.dumps({
        "schema": "collector-status/1", "items": [{"target_id": "memory-i", "phase_id": "ingest",
                                                   "state": "skipped", "reason": "unsupported_platform"}]}))


def test_ordinary_analyze_embeds_profile_link(tmp_path):
    run_dir = tmp_path / "run-profile"
    _build_minimal_run(run_dir)
    _add_skipped_profile(run_dir)
    result = analyze_run(run_dir)
    assert result["profiling"]["report"] == "reports/profiling_analysis.html"
    assert "profiling_analysis.html" in (run_dir / "reports" / "run_report.html").read_text()


def test_legacy_analyze_outputs_unchanged(tmp_path):
    run_dir = tmp_path / "legacy"
    _build_minimal_run(run_dir)
    result = analyze_run(run_dir)
    assert "profiling" not in result
    assert not (run_dir / "reports" / "profiling_analysis.json").exists()


def test_flywheel_adds_stable_reports_without_changing_analysis(tmp_path):
    from memory_bench_platform.flywheel.schema import validate_document

    run = tmp_path / "findings"
    _build_minimal_run(run)
    first = analyze_run(run)
    before = json.loads((run / "reports" / "analysis.json").read_text())
    findings = json.loads((run / "reports" / "findings.json").read_text())
    snapshot = json.loads((run / "reports" / "metric_snapshot.json").read_text())
    assert first == before
    assert "findings" not in first and "metric_snapshot" not in first
    assert snapshot["validity"]["valid"] is False
    assert first["observed_score"] == .5
    second = analyze_run(run)
    assert second == first
    assert json.loads((run / "reports" / "findings.json").read_text()) == findings
    validate_document(findings, "findings.schema.json")
    assert (run / "reports" / "analysis.md").read_text().count("## 结论") == 1
    assert (run / "reports" / "run_report.html").read_text().count('id="run-findings"') == 1
    assert "0.5" in (run / "reports" / "analysis.md").read_text()


def test_snapshot_failure_keeps_legacy_analysis_and_records_data_gap(tmp_path, monkeypatch):
    from memory_bench_platform.flywheel import snapshot

    run = tmp_path / "extractor-failure"
    _build_minimal_run(run)
    analyze_run(run)  # A stale successful extraction must not survive a failed refresh.

    def fail(_):
        raise RuntimeError("private answer https://private.example sk-private")

    monkeypatch.setattr(snapshot, "write_snapshot", fail)
    result = analyze_run(run)
    assert result["observed_score"] == .5
    assert (run / "reports" / "analysis.json").exists()
    assert (run / "reports" / "analysis.md").exists()
    assert (run / "reports" / "run_report.html").exists()
    findings = json.loads((run / "reports" / "findings.json").read_text())
    assert any(f["subject"]["target"] == "snapshot" and f["kind"] == "data_gap" for f in findings["findings"])
    assert "private.example" not in json.dumps(findings)
    assert not (run / "reports" / "metric_snapshot.json").exists()


def test_findings_failure_does_not_interrupt_existing_reports(tmp_path, monkeypatch):
    from memory_bench_platform.flywheel import findings

    run = tmp_path / "findings-failure"
    _build_minimal_run(run)

    def fail(_):
        raise RuntimeError("secret exception text")

    monkeypatch.setattr(findings, "write_run_findings", fail)
    result = analyze_run(run)
    assert result["observed_score"] == .5
    for name in ("analysis.md", "run_report.html"):
        text = (run / "reports" / name).read_text()
        assert "data_gap" in text and "secret exception text" not in text


def test_native_analysis_automatically_writes_valid_snapshot(tmp_path):
    from flywheel_fixtures import native_run

    run = native_run(tmp_path)
    analysis = analyze_run(run)
    snapshot = json.loads((run / "reports/metric_snapshot.json").read_text())
    assert analysis["primary_score"] == .5
    assert snapshot["quality"]["primary_score"] == .5
    assert snapshot["validity"]["valid"] is True
    assert snapshot["performance"]["source"] == "step_timing"


def test_unverified_malformed_stage_refresh_cannot_keep_supported_findings(tmp_path):
    from flywheel_fixtures import profiled_run
    import shutil

    run = profiled_run(tmp_path)
    analyze_run(run)
    assert any(f["confidence"] == "supported" for f in json.loads((run / "reports/findings.json").read_text())["findings"])
    profile = json.loads((run / "reports/profiling_analysis.json").read_text())
    profile["bottleneck_candidates"][0]["stage"] = "\ud800"
    (run / "reports/profiling_analysis.json").write_text(json.dumps(profile))
    shutil.rmtree(run / "profiling")
    for name in ("phase_events.jsonl", "target_registry.json", "profiling_client_events.jsonl"):
        (run / name).unlink()
    result = analyze_run(run)
    assert result["primary_score"] == .5
    rows = json.loads((run / "reports/findings.json").read_text())["findings"]
    assert not any(f["kind"] == "bottleneck_candidate" for f in rows)
    assert "data_gap" in (run / "reports/run_report.html").read_text()


def test_reanalysis_with_only_old_profile_summary_does_not_publish_supported_findings(tmp_path):
    from flywheel_fixtures import profiled_run
    import shutil

    run = profiled_run(tmp_path)
    before = analyze_run(run)
    findings_path = run / "reports/findings.json"
    assert any(f["confidence"] == "supported" for f in json.loads(findings_path.read_text())["findings"])
    shutil.rmtree(run / "profiling")
    for name in ("phase_events.jsonl", "target_registry.json", "profiling_client_events.jsonl"):
        (run / name).unlink()
    after = analyze_run(run)
    assert after["primary_score"] == before["primary_score"]
    snapshot = json.loads((run / "reports/metric_snapshot.json").read_text())
    assert snapshot["performance"]["source"] == "step_timing"
    findings = json.loads(findings_path.read_text())
    assert not any(f["kind"] == "bottleneck_candidate" for f in findings["findings"])
    assert any(f["subject"]["target"] == "profiling" and f["kind"] == "data_gap" for f in findings["findings"])


def test_snapshot_directory_cleanup_failure_keeps_analysis_without_stale_findings(tmp_path):
    from flywheel_fixtures import native_run

    run = native_run(tmp_path)
    before = analyze_run(run)
    snapshot_path = run / "reports/metric_snapshot.json"
    snapshot_path.unlink()
    snapshot_path.mkdir()
    after = analyze_run(run)
    assert after == before
    assert not (run / "reports/findings.json").exists()
    assert snapshot_path.is_dir()
    assert "data_gap" in (run / "reports/analysis.md").read_text()
    assert "data_gap" in (run / "reports/run_report.html").read_text()


def test_marked_incomplete_profile_is_not_silently_ignored(tmp_path):
    import pytest
    run_dir = tmp_path / "incomplete"
    _build_minimal_run(run_dir)
    (run_dir / "profiling").mkdir()
    with pytest.raises(ValueError, match="phase_events"):
        analyze_run(run_dir)


def test_analyze_run_writes_analysis_json_and_md(tmp_path: Path):
    run_dir = tmp_path / "run-1"
    _build_minimal_run(run_dir)
    (run_dir / "artifacts" / "monitor" / "cpu_status.csv").write_text(
        "timestamp,summary_util_user,summary_util_sys,summary_util_idle\n"
        "2026-01-01T00:00:00,10.0,5.0,85.0\n"
        "2026-01-01T00:00:06,20.0,6.0,74.0\n"
        "2026-01-01T00:00:16,30.0,7.0,63.0\n"
        "2026-01-01T00:00:36,40.0,8.0,52.0\n",
        encoding="utf-8",
    )
    (run_dir / "artifacts" / "monitor" / "mem_status.csv").write_text(
        "timestamp,mem_free_mb,mem_used_mb\n"
        "2026-01-01T00:00:00,1000.0,2000.0\n"
        "2026-01-01T00:00:06,900.0,2100.0\n"
        "2026-01-01T00:00:16,800.0,2200.0\n"
        "2026-01-01T00:00:36,700.0,2300.0\n",
        encoding="utf-8",
    )
    (run_dir / "artifacts" / "monitor" / "disk_status.csv").write_text(
        "timestamp,read_bw_mb,write_bw_mb,disk_bw_mb,disk_free_mb\n"
        "2026-01-01T00:00:00,1.0,1.0,2.0,50000.0\n"
        "2026-01-01T00:00:06,2.0,1.5,3.5,49990.0\n"
        "2026-01-01T00:00:16,4.0,2.0,6.0,49970.0\n"
        "2026-01-01T00:00:36,3.0,2.5,5.5,49950.0\n",
        encoding="utf-8",
    )
    (run_dir / "artifacts" / "monitor" / "net_status.csv").write_text(
        "timestamp,recv_pcks_rate,sent_pcks_rate,recv_bytes_rate,sent_bytes_rate\n"
        "2026-01-01T00:00:00,10.0,5.0,1000.0,800.0\n"
        "2026-01-01T00:00:06,20.0,7.0,2000.0,1000.0\n"
        "2026-01-01T00:00:16,30.0,8.0,3000.0,1100.0\n"
        "2026-01-01T00:00:36,40.0,9.0,3500.0,1200.0\n",
        encoding="utf-8",
    )
    _write_master_log(
        run_dir,
        "[phaseA][session 1/4][direct-ov] session_1 task=t1 session_id=s1 memories=0\n"
        "[phaseA][session 2/4][direct-ov] session_2 task=t2 session_id=s2 memories=7\n",
    )
    artifacts = run_dir / "external_artifacts" / "official_small"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "qa_results.csv").write_text(
        "\n".join(
            [
                "sample_id,qi,question,expected,response,category,result,reasoning",
                "conv-1,1,Q1,A1,R1,1,CORRECT,ok",
                "conv-1,2,Q2,A2,There is no mention of that in the memory.,1,WRONG,bad",
            ]
        ),
        encoding="utf-8",
    )
    (artifacts / "phaseA_demo_meta.json").write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "plugin_namespace_config": {"final": {}},
                "ingest_sessions": [
                    {
                        "index": 1,
                        "compact_elapsed_seconds": 10.0,
                        "ov_observation": {
                            "detail": {
                                "created_at": "2026-06-15T09:15:10.000Z",
                                "updated_at": "2026-06-15T09:15:22.000Z",
                                "llm_token_usage": {"total_tokens": 100},
                                "embedding_token_usage": {"total_tokens": 20},
                            }
                        },
                    }
                ],
                "qa_rows": [
                    {
                        "qi": 1,
                        "question": "Q1",
                        "response": "A1",
                        "elapsed_seconds": 5.0,
                        "usage": {"total_tokens": 200},
                        "openclaw_session_ledger": {"found": True},
                    }
                ],
                "ov_log_tail": [],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (artifacts / "meta.json").write_text(
        json.dumps(
            {
                "overall_accuracy": 0.5,
                "total_correct": 1,
                "total_graded": 2,
                "total_questions": 2,
                "ov_closure_summary": {
                    "dominant_state": "memory_recalled_with_consistency_gap",
                },
                "ov_closure_counts": {
                    "memory_recalled_with_consistency_gap": 1,
                },
            }
        ),
        encoding="utf-8",
    )
    (artifacts / "qa_diagnostics.json").write_text(
        json.dumps(
            {
                "issues": {
                    "openviking_memory_written_but_index_unavailable": 1,
                    "openviking_direct_recall_only_mode": 1,
                }
            }
        ),
        encoding="utf-8",
    )
    (artifacts / "report.html").write_text("<html>locomo</html>", encoding="utf-8")
    (artifacts / "pipeline.log").write_text(
        "\n".join(
            [
                "  [health_check] done in 5.0s",
                "  [ingest] done in 10.0s",
                "  [qa] done in 20.0s",
            ]
        ),
        encoding="utf-8",
    )
    (artifacts / ".ingest_record.json").write_text(
        json.dumps(
            {
                "session_1": {"timestamp": 100},
                "session_2": {"timestamp": 120},
            }
        ),
        encoding="utf-8",
    )

    analysis = analyze_run(run_dir)

    assert analysis["overall_accuracy"] == 0.5
    assert analysis["failure_summary"]["retrieval_miss_count"] == 1
    assert analysis["resource_summary"]["cpu_user_peak"] == 40.0
    assert analysis["resource_summary"]["mem_used_peak_mb"] == 2300.0
    assert analysis["resource_summary"]["disk_bw_peak_mb"] == 6.0
    assert analysis["resource_summary"]["net_recv_bytes_peak"] == 3500.0
    assert analysis["resource_timeline"]["sample_count"] == 4
    assert analysis["ingest_summary"]["session_total"] == 2
    assert analysis["ingest_summary"]["zero_memory_sessions"] == 1
    assert analysis["benchmark_diagnostics"]["source"] == "locomo_test"
    assert analysis["chain_diagnostics"]["source"] == "locomo_test"
    assert any("direct recall" in note for note in analysis["analysis_notes"])
    assert analysis["chain_diagnostics"]["timing"]["steps"]["qa_seconds"] == 20.0
    assert [item["label"] for item in analysis["resource_timeline"]["phases"]] == ["health_check", "ingest", "qa"]
    assert analysis["resource_phase_summary"]["health_check"]["cpu_user_avg"] == 10.0
    assert analysis["resource_phase_summary"]["ingest"]["cpu_user_avg"] == 20.0
    assert analysis["resource_phase_summary"]["qa"]["cpu_user_avg"] == 30.0
    assert analysis["resource_phase_summary"]["qa"]["mem_used_peak_mb"] == 2200.0
    assert analysis["resource_phase_summary"]["qa"]["disk_bw_peak_mb"] == 6.0
    assert (run_dir / "reports" / "analysis.json").is_file()
    assert (run_dir / "reports" / "analysis.md").is_file()
    assert (run_dir / "reports" / "run_report.html").is_file()
    assert (run_dir / "reports" / "timing_report.json").is_file()
    assert (run_dir / "reports" / "timing_report.html").is_file()
    assert analysis["timing_report"]["duration_label_count"] >= 1
    report_html = (run_dir / "reports" / "run_report.html").read_text(encoding="utf-8")
    assert "memory_recalled_with_consistency_gap" in report_html
    assert "openviking_memory_written_but_index_unavailable" in report_html
    assert "qa_direct_recall_only" in report_html
    assert "有效模式" in report_html
    assert "Stage Timing" in report_html
    assert "Stage Timeline" in report_html
    assert "ingest_seconds" in report_html
    assert "Chain Diagnostics" in report_html
    assert "CPU Usage Timeline" in report_html
    assert "Memory Usage Timeline" in report_html
    assert "Disk I/O Timeline" in report_html
    assert "Network I/O Timeline" in report_html
    assert "Resource Phases" in report_html
    assert "health_check" in report_html


def test_analyze_run_refreshes_external_result_and_summary_from_external_artifacts(tmp_path: Path):
    run_dir = tmp_path / "run-refresh"
    _build_minimal_run(run_dir)
    (run_dir / "records").mkdir(parents=True, exist_ok=True)
    (run_dir / "records" / "external_entrypoint.json").write_text(
        json.dumps({"entrypoint_id": "official_small", "benchmark_id": "locomo", "agent_id": "openclaw"}),
        encoding="utf-8",
    )
    artifacts = run_dir / "external_artifacts" / "official_small"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "qa_results.csv").write_text(
        "\n".join(
            [
                "sample_id,qi,question,expected,response,category,result,reasoning",
                "conv-1,1,Q1,A1,R1,1,CORRECT,ok",
                "conv-1,2,Q2,A2,R2,1,WRONG,bad",
            ]
        ),
        encoding="utf-8",
    )
    (run_dir / "reports" / "external_result_summary.json").write_text(
        json.dumps({"source": "csv_result", "summary": {"total_questions": 2, "total_graded": 0, "total_correct": 0}, "case_results": []}),
        encoding="utf-8",
    )

    analysis = analyze_run(run_dir)
    summary = json.loads((run_dir / "reports" / "summary.json").read_text(encoding="utf-8"))
    external = json.loads((run_dir / "reports" / "external_result_summary.json").read_text(encoding="utf-8"))
    case_results = json.loads((run_dir / "reports" / "case_results.json").read_text(encoding="utf-8"))

    assert analysis["overall_accuracy"] == 0.5
    assert summary["status"] == "passed"
    assert summary["case_total"] == 2
    assert summary["case_passed"] == 1
    assert summary["case_failed"] == 1
    assert external["summary"]["total_graded"] == 2
    assert len(case_results) == 2


def test_analyze_run_preserves_partial_status_for_invalid_locomo_result(tmp_path: Path):
    run_dir = tmp_path / "run-invalid"
    _build_minimal_run(run_dir)
    (run_dir / "records").mkdir(parents=True, exist_ok=True)
    (run_dir / "records" / "external_entrypoint.json").write_text(
        json.dumps({"entrypoint_id": "locomo_test_remote", "benchmark_id": "locomo", "agent_id": "openclaw"}),
        encoding="utf-8",
    )
    artifacts = run_dir / "external_artifacts" / "locomo_test_remote"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "qa_results.csv").write_text(
        "\n".join(
            [
                "sample_id,qi,question,expected,response,category,result,reasoning",
                "conv-1,1,Q1,A1,R1,1,WRONG,bad",
            ]
        ),
        encoding="utf-8",
    )
    (artifacts / "meta.json").write_text(
        json.dumps(
            {
                "overall_accuracy": 0.0,
                "total_correct": 0,
                "total_graded": 1,
                "total_questions": 1,
                "memory_token_totals": {
                    "provider": "openviking",
                    "llm_total": 0,
                    "embedding": 0,
                    "memories": 0,
                },
                "ov_closure_summary": {
                    "dominant_state": "qa_direct_recall_only",
                },
            }
        ),
        encoding="utf-8",
    )
    (artifacts / "qa_diagnostics.json").write_text(
        json.dumps({"issues": {"openviking_tokens_all_zero": 1}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "source_id": "locomo:locomo_test_remote",
                "source_kind": "external_benchmark_runner",
                "agent_id": "openclaw",
                "status": "invalid",
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "reports" / "summary.json").write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "status": "partial",
                "case_total": 1,
                "case_passed": 0,
                "case_failed": 1,
                "category_summary": {},
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "reports" / "case_results.json").write_text(
        json.dumps(
            [
                {
                    "case_id": "conv-1-q1",
                    "question": "Q1",
                    "expected_answer": "A1",
                    "response": "R1",
                    "passed": False,
                }
            ]
        ),
        encoding="utf-8",
    )

    analysis = analyze_run(run_dir)
    external = json.loads((run_dir / "reports" / "external_result_summary.json").read_text(encoding="utf-8"))

    assert external["summary"]["run_validity"]["valid"] is False
    assert analysis["benchmark_diagnostics"]["run_validity"]["valid"] is False


def test_analyze_run_writes_timing_report_for_official_sample0(tmp_path: Path):
    run_dir = tmp_path / "run-sample0"
    _build_minimal_run(run_dir)
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "source_id": "locomo:official_sample0",
                "source_kind": "external_benchmark_runner",
                "agent_id": "openclaw",
                "status": "passed",
            }
        ),
        encoding="utf-8",
    )
    remote_logs = run_dir / "external_artifacts" / "official_sample0" / "remote_logs"
    remote_logs.mkdir(parents=True, exist_ok=True)
    (remote_logs / "sample0.master.log").write_text(
        "[phaseA][session 1/19][direct-ov] session_1 task=t1 session_id=s1 memories=3\n",
        encoding="utf-8",
    )
    artifacts = run_dir / "external_artifacts" / "official_sample0"
    (artifacts / "phaseA_on_19sessions_run-sample0_meta.json").write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "plugin_namespace_config": {"final": {}},
                "ingest_sessions": [
                    {
                        "index": 1,
                        "compact_elapsed_seconds": 3.0,
                        "ov_observation": {
                            "detail": {
                                "created_at": "2026-06-15T18:00:00.000Z",
                                "updated_at": "2026-06-15T18:00:04.000Z",
                                "llm_token_usage": {"total_tokens": 80},
                                "_ov_task": {
                                    "created_at": "2026-06-15T18:00:01.000Z",
                                    "updated_at": "2026-06-15T18:00:03.000Z",
                                    "result": {
                                        "telemetry_summary": {
                                            "operation": "session_commit_phase2",
                                            "duration_ms": 2000,
                                        }
                                    },
                                },
                            }
                        },
                    }
                ],
                "qa_rows": [
                    {
                        "qi": 109,
                        "question": "Q109",
                        "response": "A109",
                        "elapsed_seconds": 6.0,
                        "usage": {"total_tokens": 120},
                    }
                ],
                "ov_log_tail": [],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    analysis = analyze_run(run_dir)

    assert analysis["timing_report"]["duration_label_count"] >= 1
    assert (run_dir / "reports" / "timing_report.json").is_file()
    assert (run_dir / "reports" / "timing_report.html").is_file()


def test_analyze_run_tolerates_missing_cpu_monitor_file(tmp_path: Path):
    run_dir = tmp_path / "run-2"
    _build_minimal_run(run_dir)
    (run_dir / "artifacts" / "monitor" / "cpu_status.csv").unlink()
    (run_dir / "artifacts" / "monitor" / "mem_status.csv").unlink()
    (run_dir / "artifacts" / "monitor" / "disk_status.csv").unlink()
    (run_dir / "artifacts" / "monitor" / "net_status.csv").unlink()
    (run_dir / "reports" / "case_results.json").write_text(
        json.dumps(
            [
                {
                    "case_id": "c1",
                    "question": "Q",
                    "expected_answer": "A",
                    "response": "",
                    "passed": False,
                }
            ]
        ),
        encoding="utf-8",
    )
    (run_dir / "reports" / "summary.json").write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "status": "partial",
                "case_total": 1,
                "case_passed": 0,
                "case_failed": 1,
                "category_summary": {},
            }
        ),
        encoding="utf-8",
    )

    analysis = analyze_run(run_dir)

    assert analysis["failure_summary"]["format_or_empty_count"] == 1
    assert analysis["resource_summary"]["cpu_sample_count"] == 0


def test_analyze_run_falls_back_to_external_monitor_files(tmp_path: Path):
    run_dir = tmp_path / "run-fallback-monitor"
    _build_minimal_run(run_dir)
    (run_dir / "artifacts" / "monitor" / "cpu_status.csv").unlink()
    (run_dir / "artifacts" / "monitor" / "mem_status.csv").unlink()
    (run_dir / "artifacts" / "monitor" / "disk_status.csv").unlink()
    (run_dir / "artifacts" / "monitor" / "net_status.csv").unlink()
    artifacts = run_dir / "external_artifacts" / "locomo_test_remote" / "monitor"
    artifacts.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "source_id": "locomo:locomo_test_remote",
                "source_kind": "external_benchmark_runner",
                "agent_id": "openclaw",
                "status": "partial",
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "records").mkdir(parents=True, exist_ok=True)
    (run_dir / "records" / "external_entrypoint.json").write_text(
        json.dumps({"entrypoint_id": "locomo_test_remote"}),
        encoding="utf-8",
    )
    (artifacts / "cpu_status.csv").write_text(
        "timestamp,summary_util_user,summary_util_sys,summary_util_idle\n"
        "1,11.0,4.0,85.0\n"
        "2,21.0,8.0,71.0\n",
        encoding="utf-8",
    )
    (artifacts / "mem_status.csv").write_text(
        "timestamp,mem_free_mb,mem_used_mb\n"
        "1,800.0,2200.0\n"
        "2,750.0,2250.0\n",
        encoding="utf-8",
    )
    (artifacts / "disk_status.csv").write_text(
        "timestamp,read_bw_mb,write_bw_mb,disk_bw_mb,disk_free_mb\n"
        "1,1.0,1.0,2.0,50000.0\n"
        "2,2.0,2.0,4.0,49990.0\n",
        encoding="utf-8",
    )
    (artifacts / "net_status.csv").write_text(
        "timestamp,recv_pcks_rate,sent_pcks_rate,recv_bytes_rate,sent_bytes_rate\n"
        "1,10.0,4.0,1000.0,500.0\n"
        "2,11.0,5.0,1200.0,700.0\n",
        encoding="utf-8",
    )

    analysis = analyze_run(run_dir)

    assert analysis["resource_summary"]["cpu_user_peak"] == 21.0
    assert analysis["resource_summary"]["mem_used_peak_mb"] == 2250.0
    assert analysis["resource_summary"]["disk_bw_peak_mb"] == 4.0


def test_analyze_run_prefers_external_monitor_files_for_locomo_runner(tmp_path: Path):
    run_dir = tmp_path / "run-prefer-external-monitor"
    _build_minimal_run(run_dir)
    artifacts = run_dir / "external_artifacts" / "locomo_test_remote" / "monitor"
    artifacts.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "source_id": "locomo:locomo_test_remote",
                "source_kind": "external_benchmark_runner",
                "agent_id": "openclaw",
                "status": "partial",
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "records").mkdir(parents=True, exist_ok=True)
    (run_dir / "records" / "external_entrypoint.json").write_text(
        json.dumps({"entrypoint_id": "locomo_test_remote"}),
        encoding="utf-8",
    )
    (artifacts / "cpu_status.csv").write_text(
        "timestamp,summary_util_user,summary_util_sys,summary_util_idle\n"
        "1,41.0,4.0,55.0\n"
        "2,51.0,8.0,41.0\n",
        encoding="utf-8",
    )
    (artifacts / "mem_status.csv").write_text(
        "timestamp,mem_free_mb,mem_used_mb\n"
        "1,0.0,120.0\n"
        "2,0.0,180.0\n",
        encoding="utf-8",
    )
    (artifacts / "disk_status.csv").write_text(
        "timestamp,read_bw_mb,write_bw_mb,disk_bw_mb,disk_free_mb\n"
        "1,0.5,0.5,1.0,0.0\n"
        "2,1.5,1.5,3.0,0.0\n",
        encoding="utf-8",
    )
    (artifacts / "net_status.csv").write_text(
        "timestamp,recv_pcks_rate,sent_pcks_rate,recv_bytes_rate,sent_bytes_rate\n"
        "1,1.0,1.0,10.0,20.0\n"
        "2,2.0,2.0,30.0,40.0\n",
        encoding="utf-8",
    )

    analysis = analyze_run(run_dir)

    assert analysis["resource_summary"]["cpu_user_peak"] == 51.0
    assert analysis["resource_summary"]["mem_used_peak_mb"] == 180.0


def test_cli_analyze_run_generates_analysis_files(tmp_path: Path):
    run_dir = tmp_path / "run-3"
    _build_minimal_run(run_dir)

    main(["analyze-run", "--run-dir", str(run_dir)])

    assert (run_dir / "reports" / "analysis.json").is_file()
    assert (run_dir / "reports" / "analysis.md").is_file()


def test_classify_failure_treats_explicit_no_info_variants_as_retrieval_miss():
    samples = [
        "The recalled memories don't mention a charity race.",
        "Based on the recalled memories, I don't have information about Melanie's camping plans.",
        "Based on the recalled memories, there is no explicit information about how Melanie prioritizes self-care.",
        "Based on the recalled memories, there isn't explicit information about a specific kind of place she wants to create.",
        "Based on the recalled memories, there's no explicit mention of Caroline pursuing counseling or what motivated her to do so.",
    ]

    for response in samples:
        bucket, reason = classify_failure(
            {
                "question": "Q",
                "response": response,
                "passed": False,
            }
        )
        assert bucket == "retrieval_miss", (response, bucket, reason)


def test_classify_failure_treats_auth_errors_as_operator_failure():
    bucket, reason = classify_failure(
        {
            "question": "Q",
            "response": "",
            "passed": False,
            "error_detail": "Error: Error code: 401 - {'error': {'message': 'Missing Authentication header', 'code': 401}}",
        }
    )
    assert bucket == "operator_error"
    assert "auth" in reason.lower() or "401" in reason


@pytest.mark.parametrize("degraded,expected", [(True, "—"), (False, "0.00%")])
def test_html_distinguishes_unavailable_accuracy_from_zero(tmp_path, degraded, expected):
    run_dir = tmp_path / "accuracy"
    _build_minimal_run(run_dir)
    summary_file = run_dir / "reports" / "summary.json"
    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    summary["benchmark_score"] = None if degraded else 0.0
    if degraded:
        summary["run_validity"] = {"valid": False, "reasons": ["memory_compact_timeout"]}
    summary_file.write_text(json.dumps(summary), encoding="utf-8")

    analysis = analyze_run(run_dir)
    assert analysis["overall_accuracy"] == (None if degraded else 0.0)
    report = (run_dir / "reports" / "run_report.html").read_text(encoding="utf-8")
    assert f'Overall Accuracy</div><div class="metric-value">{expected}</div>' in report


@pytest.mark.parametrize("valid", [True, False])
def test_recall_degradation_reports_recall_failure_with_formal_validity(tmp_path, valid):
    run_dir = tmp_path / "recall-degradation"
    _build_minimal_run(run_dir)
    path = run_dir / "reports" / "summary.json"
    summary = json.loads(path.read_text(encoding="utf-8"))
    summary["benchmark_score"] = 0.5 if valid else None
    summary["run_validity"] = {"valid": valid, "reasons": [] if valid else ["runtime_failure_rate_above_maximum"]}
    summary["resource_summary"] = {"evaluation": {
        "degraded_qa": {"graded": 1, "correct": 1, "accuracy": 1.0},
        "qa_paths": {"setup_failed": {"cases": 0}, "recall_failed": {"cases": 1}},
    }}
    path.write_text(json.dumps(summary), encoding="utf-8")

    analysis = analyze_run(run_dir)
    assert analysis["overall_accuracy"] == (0.5 if valid else None)
    assert analysis["degraded_qa"]["accuracy"] == 1.0
    html = (run_dir / "reports" / "run_report.html").read_text(encoding="utf-8")
    expected = "50.00%" if valid else "—"
    assert f'Overall Accuracy</div><div class="metric-value">{expected}</div>' in html
    note, = [note for note in analysis["analysis_notes"] if note.startswith("Degraded QA")]
    assert "memory recall failure" in note
    assert "compact timeout" not in note and "history preparation" not in note


@pytest.mark.parametrize("metric,score", [("accuracy", 0.8), ("mean_category_score", 0.625),
                                         ("accuracy", 0.0), ("accuracy", None)])
@pytest.mark.parametrize("reason", ["memory_compact_timeout", "runtime_failure_rate_above_maximum"])
def test_failed_run_keeps_observed_score_and_coverage(tmp_path, metric, score, reason):
    run_dir = tmp_path / "observed-score"
    _build_minimal_run(run_dir)
    path = run_dir / "reports" / "summary.json"
    summary = json.loads(path.read_text())
    summary.update(
        primary_metric=metric, benchmark_score=None, raw_benchmark_score=score,
        case_total=5, case_passed=0 if score is None else 3,
        case_ungraded=5 if score is None else 1,
        run_validity={"valid": False, "reasons": [reason]},
    )
    path.write_text(json.dumps(summary))

    analysis = analyze_run(run_dir)
    assert analysis["primary_score"] is None
    assert analysis["observed_score"] == score
    assert analysis["case_graded"] == (0 if score is None else 4)
    assert analysis["evaluation_coverage"] == (0.0 if score is None else 0.8)
    assert analysis["run_validity"]["reasons"] == [reason]
    report = (run_dir / "reports" / "run_report.html").read_text()
    label = "Overall Accuracy" if metric == "accuracy" else metric
    display = "—" if score is None else f"{score * 100:.2f}%"
    assert f"Observed {label} (graded answers only)</div><div class=\"metric-value\">{display}</div>" in report
    assert "Evaluation Coverage" in report
    assert "ungraded" in report
    assert "observed_score:" in (run_dir / "reports" / "analysis.md").read_text()
    # Both machine-readable and human-readable exports retain the result.
    assert analysis["observed_score"] == json.loads(
        (run_dir / "reports" / "analysis.json").read_text())["observed_score"]


@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("results,score,graded", [
    (["CORRECT", "CORRECT", "CORRECT", "WRONG", ""], 0.75, 4),
    (["", "", "", "", ""], None, 0),
    (["WRONG", "WRONG", "WRONG", "WRONG", "WRONG"], 0.0, 5),
])
def test_external_observed_score_uses_actual_grades(tmp_path, archived, results, score, graded):
    from memory_bench_platform.external_report_import import import_external_result

    run_dir = tmp_path / "external-grades"
    _build_minimal_run(run_dir)
    artifacts = run_dir / "external_artifacts" / "official_small"
    artifacts.mkdir(parents=True)
    header = "sample_id,qi,question,expected,response,category,result,reasoning"
    rows = [f"conv-1,{i},Q,A,R,1,{result}," for i, result in enumerate(results)]
    (artifacts / "qa_results.csv").write_text("\n".join([header, *rows]) + "\n")
    if archived:
        imported = import_external_result(artifacts)
        (run_dir / "reports" / "external_result_summary.json").write_text(json.dumps(imported))
        (run_dir / "reports" / "case_results.json").write_text(json.dumps(imported["case_results"]))
        # Emulate an older summary without case_ungraded; no refresh is performed.
        path = run_dir / "reports" / "summary.json"
        summary = json.loads(path.read_text())
        summary.update(case_total=5, case_passed=results.count("CORRECT"))
        path.write_text(json.dumps(summary))
        path = run_dir / "run.json"
        record = json.loads(path.read_text())
        record["source_kind"] = "benchmark"
        path.write_text(json.dumps(record))

    analysis = analyze_run(run_dir)
    assert analysis["case_graded"] == graded
    assert analysis["failure_summary"]["correct_count"] == results.count("CORRECT")
    assert analysis["failure_summary"]["wrong_count"] == results.count("WRONG")
    assert analysis["failure_summary"]["ungraded_count"] == 5 - graded
    assert analysis["case_ungraded"] == 5 - graded
    assert analysis["evaluation_coverage"] == graded / 5
    assert analysis["observed_score"] == score
    if not archived:
        summary = json.loads((run_dir / "reports" / "summary.json").read_text())
        assert summary["case_ungraded"] == 5 - graded
    report = (run_dir / "reports" / "run_report.html").read_text()
    display = "—" if score is None else f"{score * 100:.2f}%"
    assert f'Observed Overall Accuracy (graded answers only)</div><div class="metric-value">{display}</div>' in report
    assert f"{graded} / 5 graded" in report
    assert f"{5 - graded} ungraded" in report
    assert f"{graded / 5 * 100:.2f}%" in report
    exported = json.loads((run_dir / "reports" / "analysis.json").read_text())
    assert exported["observed_score"] == score
    assert exported["case_graded"] == graded
    markdown = (run_dir / "reports" / "analysis.md").read_text()
    assert f"- evaluation_coverage: {graded} / 5" in markdown
    assert f"- observed_score: {score}" in markdown


@pytest.mark.parametrize("ungraded_row", [
    {"passed": None, "label": "judge-error"},
    {"passed": False, "label": "ungraded"},
])
@pytest.mark.parametrize("raw_score,expected", [(None, 0.75), (0.625, 0.625), (0.0, 0.0)])
def test_legacy_score_fallback_shares_coverage_denominator(tmp_path, ungraded_row, raw_score, expected):
    run_dir = tmp_path / "legacy-grades"
    _build_minimal_run(run_dir)
    path = run_dir / "reports" / "summary.json"
    summary = json.loads(path.read_text())
    summary.update(case_total=5, case_passed=3, case_failed=1)
    if raw_score is not None:
        summary["raw_benchmark_score"] = raw_score
    assert "case_ungraded" not in summary
    path.write_text(json.dumps(summary))
    rows = [
        {"case_id": f"q{i}", "passed": i < 3, "label": "correct" if i < 3 else "wrong"}
        for i in range(4)
    ] + [{"case_id": "q4", **ungraded_row}]
    (run_dir / "reports" / "case_results.json").write_text(json.dumps(rows))

    analysis = analyze_run(run_dir)
    assert analysis["case_graded"] == 4
    assert analysis["case_ungraded"] == 1
    assert analysis["evaluation_coverage"] == 0.8
    assert analysis["observed_score"] == expected
    assert analysis["failure_summary"]["correct_count"] == 3
    assert analysis["failure_summary"]["wrong_count"] == 1
    assert analysis["failure_summary"]["ungraded_count"] == 1
    html = (run_dir / "reports" / "run_report.html").read_text()
    assert f'Observed Overall Accuracy (graded answers only)</div><div class="metric-value">{expected * 100:.2f}%</div>' in html
    assert "4 / 5 graded" in html


def test_non_release_plugin_in_reports(tmp_path):
    from memory_bench_platform.integration import build_run_contract

    _build_minimal_run(tmp_path)
    contract = build_run_contract("locomo", "deepseek-harness", "ogmemory", "agent_plugin")
    package = contract["memory_plugin_runtime"]["package"]
    record = json.loads((tmp_path / "run.json").read_text())
    record["agent_version_policy"] = {"default_selection": "latest_official_release_tag"}
    record["version_selection"] = {"agent": {"targets": [{
        "distribution": "deepseek-harness-sdk", "actual_version": "0.2.1rc2",
        "selected_by": "user_specified_official_version",
    }]}}
    (tmp_path / "run.json").write_text(json.dumps(record))
    (tmp_path / "records").mkdir(exist_ok=True)
    (tmp_path / "records/run_contract.json").write_text(json.dumps(contract))
    analysis = analyze_run(tmp_path)
    assert analysis["memory_plugin_package"]["release_build"] is False
    for name in ("analysis.json", "analysis.md", "run_report.html"):
        report = (tmp_path / "reports" / name).read_text()
        assert "deepseek-harness-sdk 0.2.1rc2" in report
        assert "latest_official_release_tag" in report and "user_specified_official_version" in report
        assert "Non-release build" in report and package["source_commit"] in report and package["sha256"] in report
