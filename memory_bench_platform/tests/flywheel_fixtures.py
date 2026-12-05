"""Small native archives; business text must never enter their snapshots."""

from copy import deepcopy
import json
from pathlib import Path

import yaml

from memory_bench_platform.flywheel.schema import sha256_json
from memory_bench_platform.paths import SKILLS_ROOT
from test_flywheel_schema import _hardware, _protocol, _topology, SHA


def put(run, name, value):
    path = run / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def native_run(root: Path, benchmark="locomo", rows=None):
    from memory_bench_platform.flywheel.snapshot import quality_declaration
    from memory_bench_platform.protocol import RunRecord, ReportSummary

    run = root / "archived-run"
    rows = rows or [
        ("private sample", "private category", 1),
        ("private sample", "private category", 0),
    ]
    cases, results = [], []
    for index, (sample, category, score) in enumerate(rows):
        case_id = f"customer question {index}"
        cases.append(
            dict(
                case_id=case_id,
                run_id="run-1",
                judge_mode="external",
                title="private title",
                goal="private goal",
                capability="qa",
                reference=dict(
                    sample_id=sample, category=category, question="secret question"
                ),
                source_metadata=dict(sample_id=sample, category=category),
            )
        )
        results.append(
            dict(
                case_id=case_id,
                passed=score == 1 if score is not None else None,
                score=score,
                response="private answer",
                rationale="private rationale",
            )
        )
    protocol = _protocol()
    protocol["quality"].update(capability="unknown", aggregation=None)
    protocol["quality"]["primary_metric"] = (
        "accuracy" if benchmark == "locomo" else "mean_category_score"
    )
    evaluation = yaml.safe_load(
        (SKILLS_ROOT / "benchmarks" / benchmark / "manifest.yaml").read_text()
    )["evaluation"]
    protocol["quality"].update(quality_declaration(benchmark, evaluation))
    protocol["expected_case_set_sha256"] = sha256_json(
        sorted(
            [{k: v for k, v in case.items() if k != "run_id"} for case in cases],
            key=lambda case: case["case_id"],
        )
    )
    context = dict(
        schema="deployment-context/1",
        deployment="suite",
        combination="combo",
        memory_instance="memory-1",
        deployment_config_sha256=SHA,
        config_hashes={"memory/config.json": SHA},
        image_ids={"memory": "sha256:" + SHA},
        topology=_topology(),
        execution=protocol["execution"],
        dataset_sha256=SHA,
        model_mode="real-model",
        protocol_status="frozen",
        protocol=protocol,
        preparation_result=dict(state_verified=True, state_digest=SHA, round=1),
        hardware=_hardware(),
        declared_policy_sha256=SHA,
    )
    record = dict(
        run_id="run-1",
        source_id=benchmark,
        source_kind="benchmark_scenario",
        benchmark_version="1.0",
        agent_id="openclaw",
        agent_version="1.0",
        memory_backend="ogmemory",
        config=dict(
            data_path="/private/live/dataset", memory_integration="backend_direct"
        ),
        environment=dict(
            experiment_evidence=dict(
                state_verified=True,
                state_digest=SHA,
                post_state_digest=SHA,
                failure_kind=None,
                reason=None,
            )
        ),
        started_at="2026-12-01T10:00:00Z",
        ended_at="2026-12-01T10:00:01Z",
        status="passed",
    )
    record = RunRecord(**record).model_dump(mode="json")
    graded = sum(value is not None for _, _, value in rows)
    passed = sum(value == 1 for _, _, value in rows)
    summary = ReportSummary(
        run_id="run-1",
        status="passed",
        primary_metric=evaluation["primary_metric"],
        case_total=len(rows),
        case_passed=passed,
        case_failed=graded - passed,
        case_ungraded=len(rows) - graded,
        evaluation_coverage=graded / len(rows),
        run_validity={"valid": True},
    ).model_dump(mode="json")
    for name, value in {
        "run.json": record,
        "records/deployment_context.json": context,
        "records/run_contract.json": {"evaluation": evaluation},
        "records/cases.json": cases,
        "reports/case_results.json": results,
        "reports/summary.json": summary,
        "reports/analysis.json": {
            "resource_summary": {"cpu_mean_pct": 12.0, "mem_used_peak_mb": 25.0}
        },
        "records/steps.json": [
            dict(step_id="s1", operator_kind="memory", inputs={"action": "recall"})
        ],
        "records/step_results.json": [
            dict(
                step_result_id="s1-1",
                step_id="s1",
                attempt=1,
                status="passed",
                duration_ms=10,
                started_at="2026-12-01T10:00:00Z",
                ended_at="2026-12-01T10:00:01Z",
            )
        ],
    }.items():
        put(run, name, deepcopy(value))
    return run


def profiling(run):
    put(
        run,
        "reports/profiling_analysis.json",
        {
            "overall": {"recall": {"count": 999}},
            "trace": {"validity": {"valid": False}},
        },
    )
    put(
        run,
        "target_registry.json",
        {
            "schema": "target-registry/1",
            "targets": [
                {
                    "target_id": "memory",
                    "role": "memory",
                    "physical_instance_id": "memory-1",
                }
            ],
        },
    )
    put(
        run,
        "profiling/collector_status.json",
        {"schema": "collector-status/1", "items": []},
    )
    phase = dict(
        schema="phase-event/1",
        run_id="run-1",
        phase_id="recall",
        parent_phase_id=None,
        target_id="memory",
        start_utc="2026-12-01T10:00:00Z",
        end_utc="2026-12-01T10:00:01Z",
        start_monotonic_ns=0,
        end_monotonic_ns=1000000000,
        state="completed",
        request_count=3,
        warmup=False,
    )
    (run / "phase_events.jsonl").write_text(json.dumps(phase) + "\n")
    events = [
        dict(
            run_id="run-1",
            request_id=f"request-{i}",
            operation="search",
            status="ok" if i == 0 else "failed",
            started_utc=start,
            ended_utc=end,
        )
        for i, (start, end) in enumerate(
            [
                ("2026-12-01T10:00:00Z", "2026-12-01T10:00:00.010Z"),
                ("2026-12-01T10:00:00.500Z", "2026-12-01T10:00:00.530Z"),
                ("2026-12-01T10:00:01Z", "2026-12-01T10:00:01.050Z"),
            ]
        )
    ]
    (run / "profiling_client_events.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events)
    )


def profiled_run(root, *, confidence="supported", stage="vector_search"):
    """Native archive with a real, reproducible internal-stage candidate."""
    from memory_bench_platform.profiling_analysis import analyze_profiling_archive

    run = native_run(root)
    profiling(run)
    (run / "reports/profiling_analysis.json").unlink()
    event = dict(run_id="run-1", request_id="request-1", operation="search",
                 status="ok", started_utc="2026-12-01T10:00:00Z",
                 ended_utc="2026-12-01T10:00:00.100Z")
    clients = [event]
    if confidence == "hypothesis":
        clients.append({**event, "request_id": "request-2"})
    (run / "profiling_client_events.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in clients))
    put(run, "profiling/stage_map.json", {"schema": "stage-map/1", "stages": {
        "leaf": dict(category=stage, role="leaf", operation="search")}})
    span = dict(kind="memory_perf", run_id="run-1", instance_id="memory-1",
                user_id=None, request_id="request-1", operation="search", stage="leaf",
                span_role="leaf", span_id="span-1", duration_ms=80, status="ok",
                prompt="private answer https://private.example sk-private")
    (run / "profiling/perf_trace_events.jsonl").write_text(json.dumps(span) + "\n")
    analyze_profiling_archive(run)
    return run
