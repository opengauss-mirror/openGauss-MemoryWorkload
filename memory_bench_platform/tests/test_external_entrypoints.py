from pathlib import Path
import os
import sys
import json

import pytest

from memory_bench_platform.integration import classify_entrypoint, execute_external_runner, resolve_benchmark_entrypoint


class _Monitor:
    def __init__(self, *args, **kwargs):
        pass

    def setup_writers(self):
        pass

    def start_background_sampling(self):
        pass

    def stop_background_sampling(self):
        pass

    def capture_once(self):
        return {
            "summary_util_idle": 100.0,
            "summary_util_user": 0.0,
            "summary_util_sys": 0.0,
        }


def test_classify_entrypoint_marks_official_locomo_script_as_external():
    entry = {"external_runner": "benchmark/locomo/openclaw/run_clean_small_in_container.sh"}
    assert classify_entrypoint(entry) == "external_runner"


@pytest.mark.parametrize("entry", ["official_small", "official_sample0", "locomo_test_remote", "openclaw_import"])
@pytest.mark.parametrize("backend,mode", [
    ("mem0", "backend_direct"), ("mem0", "agent_plugin"), ("ogmemory", "backend_direct"), ("ogmemory", "agent_plugin"),
])
def test_locomo_external_entries_reject_harness_before_archiving(entry, backend, mode, tmp_path, monkeypatch, capsys):
    from memory_bench_platform import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOCOMO_OPENCLAW_IMPORT_MODE", "copy")
    monkeypatch.setattr(cli, "_build_version_selection", lambda *a, **kw: pytest.fail("version selection started"))
    monkeypatch.setattr(cli, "execute_external_runner", lambda *a, **kw: pytest.fail("external runner started"))
    with pytest.raises(SystemExit) as exc:
        cli.main(["run", "--benchmark", "locomo", "--agent", "deepseek-harness",
                  "--memory-backend", backend, "--memory-integration", mode, "--entrypoint", entry])
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert f"locomo:{entry} does not support agent deepseek-harness" in error
    assert "Supported agents: openclaw" in error
    assert not (tmp_path / "runs").exists()


def test_resolve_benchmark_entrypoint_reads_manifest_external_runner():
    entrypoint = resolve_benchmark_entrypoint("locomo", "official_small")
    assert entrypoint.entrypoint_kind == "external_runner"
    assert entrypoint.command[0] == "bash"
    assert entrypoint.command[-1].endswith(
        "skills/benchmarks/locomo/tooling/test_entrypoints/run_official_locomo_small.sh"
    )


def test_resolve_benchmark_entrypoint_reads_sample0_wrapper():
    entrypoint = resolve_benchmark_entrypoint("locomo", "official_sample0")
    assert entrypoint.entrypoint_kind == "external_runner"
    assert entrypoint.command[0] == "bash"
    assert entrypoint.command[-1].endswith(
        "skills/benchmarks/locomo/tooling/test_entrypoints/run_official_locomo_sample.sh"
    )


def test_resolve_benchmark_entrypoint_reads_locomo_test_remote_wrapper():
    entrypoint = resolve_benchmark_entrypoint("locomo", "locomo_test_remote")
    assert entrypoint.entrypoint_kind == "external_runner"
    assert entrypoint.command[0] == "bash"
    assert entrypoint.command[-1].endswith(
        "skills/benchmarks/locomo/tooling/test_entrypoints/run_locomo_test_remote.sh"
    )


def test_resolve_benchmark_entrypoint_reads_openclaw_import_wrapper():
    entrypoint = resolve_benchmark_entrypoint("locomo", "openclaw_import")
    assert entrypoint.entrypoint_kind == "external_runner"
    assert entrypoint.command[0] == "bash"
    assert entrypoint.command[-1].endswith(
        "skills/benchmarks/locomo/tooling/test_entrypoints/run_locomo_openclaw_import.sh"
    )


def test_openclaw_import_entrypoint_defaults_to_full_openclaw_execution():
    script = (
        Path(__file__).resolve().parents[1]
        / "skills"
        / "benchmarks"
        / "locomo"
        / "tooling"
        / "test_entrypoints"
        / "run_locomo_openclaw_import.sh"
    )
    text = script.read_text(encoding="utf-8")
    assert 'MODE="${LOCOMO_OPENCLAW_IMPORT_MODE:-execute}"' in text
    assert 'LOCOMO_TEST_CONFIG="${LOCOMO_TEST_CONFIG:-openclaw-small-stable.toml}"' in text
    assert 'exec "${SCRIPT_DIR}/run_locomo_test_remote.sh"' in text


def test_openclaw_import_entrypoint_copy_mode_copies_existing_locomo_result(tmp_path: Path):
    source_dir = tmp_path / "openclaw-export"
    output_dir = tmp_path / "platform-output"
    source_dir.mkdir()
    (source_dir / "meta.json").write_text(
        json.dumps(
            {
                "overall_accuracy": 0.5,
                "total_correct": 1,
                "total_graded": 2,
                "total_questions": 2,
                "accuracy_by_category": {},
                "memory_token_totals": {},
                "token_totals": {},
            }
        ),
        encoding="utf-8",
    )
    (source_dir / "qa_results.csv").write_text(
        "sample_id,qi,question,expected,response,category,result,input_tokens,output_tokens,total_tokens\n"
        "sample0,1,q1,a1,r1,1,CORRECT,1,1,2\n"
        "sample0,2,q2,a2,r2,1,WRONG,1,1,2\n",
        encoding="utf-8",
    )
    entrypoint = resolve_benchmark_entrypoint("locomo", "openclaw_import")

    result = execute_external_runner(
        entrypoint,
        env={
            **os.environ,
            "RUN_ID": "openclaw-import-test",
            "OUTPUT_DIR": str(output_dir),
            "DATA_PATH": str(source_dir),
            "LOCOMO_OPENCLAW_IMPORT_MODE": "copy",
        },
        cwd=Path(__file__).resolve().parents[2],
    )

    assert result["status"] == "passed"
    assert (output_dir / "qa_results.csv").exists()
    assert (output_dir / "meta.json").exists()
    assert json.loads((output_dir / "openclaw_import_manifest.json").read_text(encoding="utf-8"))["source"] == "openclaw_locomo_import"


def test_execute_external_runner_captures_process_result(tmp_path: Path):
    script = tmp_path / "runner.py"
    script.write_text(
        "import os\n"
        "from pathlib import Path\n"
        "Path(os.environ['OUTPUT_DIR']).mkdir(parents=True, exist_ok=True)\n"
        "print('runner-ok')\n",
        encoding="utf-8",
    )
    from memory_bench_platform.protocol import EntryPointRecord

    result = execute_external_runner(
        EntryPointRecord(
            entrypoint_id="test",
            entrypoint_kind="external_runner",
            command=[sys.executable, str(script)],
        ),
        env={**os.environ, "OUTPUT_DIR": str(tmp_path / "out")},
        cwd=tmp_path,
    )
    assert result["status"] == "passed"
    assert result["exit_code"] == 0
    assert "runner-ok" in result["stdout"]


def test_external_runner_missing_output_becomes_failed_summary(monkeypatch, tmp_path: Path):
    from memory_bench_platform import cli as cli_module

    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(
        cli_module,
        "_plan_from_args",
        lambda args: type(
            "Plan",
            (),
            {
                "run_id": "run-ext-fail",
                "benchmark_id": args.benchmark,
                "agent_id": args.agent,
                "benchmark_version": None,
                "agent_version": None,
                "memory_backend": None,
                "hardware_profile": None,
            },
        )(),
    )
    monkeypatch.setattr(
        cli_module,
        "resolve_benchmark_entrypoint",
        lambda benchmark, entrypoint_id: type(
            "EntryPoint",
            (),
            {
                "entrypoint_id": "official_small",
                "entrypoint_kind": "external_runner",
                "command": ["bash", "dummy.sh"],
                "metadata": {},
            },
        )(),
    )
    monkeypatch.setattr(
        cli_module,
        "execute_external_runner",
        lambda entrypoint, env, cwd=None: {"status": "passed", "exit_code": 0, "stdout": "", "stderr": ""},
    )
    monkeypatch.setattr(cli_module.Path, "cwd", lambda: tmp_path)

    cli_module.main(["run", "--benchmark", "locomo", "--agent", "openclaw", "--entrypoint", "official_small"])

    run_dir = tmp_path / "runs" / "run-ext-fail"
    summary = json.loads((run_dir / "reports" / "summary.json").read_text(encoding="utf-8"))
    entry = json.loads((run_dir / "records" / "external_entrypoint.json").read_text(encoding="utf-8"))
    assert summary["status"] == "failed"
    assert "external_error" in summary["resource_summary"]
    assert entry["status"] == "failed"


def test_cli_run_openclaw_import_entrypoint_copy_mode_builds_platform_report(monkeypatch, tmp_path: Path):
    from memory_bench_platform import cli as cli_module

    source_dir = tmp_path / "openclaw-export"
    source_dir.mkdir()
    (source_dir / "meta.json").write_text(
        json.dumps(
            {
                "overall_accuracy": 0.5,
                "total_correct": 1,
                "total_graded": 2,
                "total_questions": 2,
                "accuracy_by_category": {},
                "memory_token_totals": {},
                "token_totals": {"total_tokens": 4},
            }
        ),
        encoding="utf-8",
    )
    (source_dir / "qa_results.csv").write_text(
        "sample_id,qi,question,expected,response,category,result,input_tokens,output_tokens,total_tokens\n"
        "sample0,1,q1,a1,r1,1,CORRECT,1,1,2\n"
        "sample0,2,q2,a2,r2,1,WRONG,1,1,2\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOCOMO_OPENCLAW_IMPORT_MODE", "copy")
    monkeypatch.setattr(
        cli_module,
        "_plan_from_args",
        lambda args: type(
            "Plan",
            (),
            {
                "run_id": "run-openclaw-import",
                "benchmark_id": args.benchmark,
                "agent_id": args.agent,
                "benchmark_version": None,
                "agent_version": None,
                "memory_backend": None,
                "hardware_profile": None,
            },
        )(),
    )
    monkeypatch.setattr(
        cli_module,
        "build_version_selection",
        lambda manifest, overrides=None: {
            "selection_mode": "latest_official_release_tag",
            "overridden": False,
            "targets": [],
        },
    )
    cli_module.main(
        [
            "run",
            "--benchmark",
            "locomo",
            "--agent",
            "openclaw",
            "--entrypoint",
            "openclaw_import",
            "--data-path",
            str(source_dir),
        ]
    )

    run_dir = tmp_path / "runs" / "run-openclaw-import"
    summary = json.loads((run_dir / "reports" / "summary.json").read_text(encoding="utf-8"))
    entry = json.loads((run_dir / "records" / "external_entrypoint.json").read_text(encoding="utf-8"))
    contract = json.loads((run_dir / "records" / "run_contract.json").read_text(encoding="utf-8"))
    assert summary["status"] == "passed"
    assert summary["case_total"] == 2
    assert summary["case_passed"] == 1
    assert entry["entrypoint_id"] == "openclaw_import"
    assert contract["selection"]["memory_id"] == "openviking"
    assert (run_dir / "external_artifacts" / "openclaw_import" / "openclaw_import_manifest.json").exists()
    assert (run_dir / "reports" / "run_report.html").exists()


def test_run_smoke_gate_failure_blocks_external_runner(monkeypatch, tmp_path: Path):
    from memory_bench_platform import cli as cli_module

    monkeypatch.chdir(tmp_path)
    executed = {"external": False}

    monkeypatch.setattr(
        cli_module,
        "_plan_from_args",
        lambda args: type(
            "Plan",
            (),
            {
                "run_id": "run-smoke-gated",
                "benchmark_id": args.benchmark,
                "agent_id": args.agent,
                "benchmark_version": None,
                "agent_version": None,
                "memory_backend": None,
                "hardware_profile": None,
            },
        )(),
    )
    monkeypatch.setattr(
        cli_module,
        "resolve_benchmark_entrypoint",
        lambda benchmark, entrypoint_id: type(
            "EntryPoint",
            (),
            {
                "entrypoint_id": "official_small",
                "entrypoint_kind": "external_runner",
                "command": ["bash", "dummy.sh"],
                "metadata": {},
            },
        )(),
    )

    def _fake_execute_smoke(smoke_id: str, run_dir: Path):
        return {
            "manifest": {"id": smoke_id},
            "probe": {},
            "validation": {
                "status": "failed",
                "stage_results": [
                    {
                        "case_id": "stage-session_bootstrap",
                        "question": "session_bootstrap",
                        "label": "failed",
                        "passed": False,
                        "response": "gateway_state_dir_empty",
                    }
                ],
                "issues": ["gateway_state_dir_empty"],
            },
            "report": {"html": "<html>failed</html>"},
        }

    def _fake_execute_external(*args, **kwargs):
        executed["external"] = True
        return {"status": "passed", "exit_code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(cli_module, "execute_smoke_skill", _fake_execute_smoke)
    monkeypatch.setattr(cli_module, "execute_external_runner", _fake_execute_external)
    monkeypatch.setattr(cli_module.Path, "cwd", lambda: tmp_path)

    cli_module.main(
        [
            "run",
            "--benchmark",
            "locomo",
            "--agent",
            "openclaw",
            "--entrypoint",
            "official_small",
            "--smoke-gate",
            "locomo-openclaw-openviking-minimal",
        ]
    )

    run_dir = tmp_path / "runs" / "run-smoke-gated"
    summary = json.loads((run_dir / "reports" / "summary.json").read_text(encoding="utf-8"))
    gate = json.loads((run_dir / "records" / "smoke_gate.json").read_text(encoding="utf-8"))
    assert executed["external"] is False
    assert summary["status"] == "failed"
    assert summary["resource_summary"]["smoke_gate"]["issues"] == ["gateway_state_dir_empty"]
    assert gate["validation"]["status"] == "failed"


def test_external_runner_receives_expected_version_env(monkeypatch, tmp_path: Path):
    from memory_bench_platform import cli as cli_module

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_module, "ResourceMonitor", _Monitor)

    captured = {}

    monkeypatch.setattr(
        cli_module,
        "_plan_from_args",
        lambda args: type(
            "Plan",
            (),
            {
                "run_id": "run-ext-version-env",
                "benchmark_id": args.benchmark,
                "agent_id": args.agent,
                "benchmark_version": None,
                "agent_version": None,
                "memory_backend": None,
                "hardware_profile": None,
            },
        )(),
    )
    monkeypatch.setattr(
        cli_module,
        "resolve_benchmark_entrypoint",
        lambda benchmark, entrypoint_id: type(
            "EntryPoint",
            (),
            {
                "entrypoint_id": "official_small",
                "entrypoint_kind": "external_runner",
                "command": ["bash", "dummy.sh"],
                "metadata": {},
            },
        )(),
    )
    monkeypatch.setattr(
        cli_module,
        "build_version_selection",
        lambda manifest, overrides=None: {
            "selection_mode": "latest_official_release_tag",
            "overridden": False,
            "targets": [
                {
                    "name": "openclaw" if getattr(manifest, "kind", "") == "agent" else "locomo-benchmark",
                    "upstream": "https://github.com/openclaw/openclaw"
                    if getattr(manifest, "kind", "") == "agent"
                    else "https://github.com/snap-research/locomo",
                    "resolved_default": {"status": "resolved", "resolved_version": "v2026.4.8"}
                    if getattr(manifest, "kind", "") == "agent"
                    else {"status": "resolved", "resolved_version": "v1.0.0"},
                },
                *(
                    [
                        {
                            "name": "openviking",
                            "upstream": "https://github.com/volcengine/OpenViking",
                            "resolved_default": {"status": "resolved", "resolved_version": "v0.3.24"},
                        }
                    ]
                    if getattr(manifest, "kind", "") == "agent"
                    else []
                ),
            ],
        },
    )

    def _fake_execute(entrypoint, env, cwd=None):
        captured["env"] = env
        output_dir = Path(env["OUTPUT_DIR"])
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "meta.json").write_text(
            json.dumps(
                {
                    "overall_accuracy": 0.5,
                    "total_correct": 1,
                    "total_graded": 2,
                    "total_questions": 2,
                    "accuracy_by_category": {},
                }
            ),
            encoding="utf-8",
        )
        (output_dir / "qa_results.csv").write_text(
            "question,expected_answer,response,category,result,input_tokens,output_tokens,cacheRead,cacheWrite,total_tokens\n"
            "q1,a1,r1,cat,CORRECT,1,1,0,0,2\n"
            "q2,a2,r2,cat,WRONG,1,1,0,0,2\n",
            encoding="utf-8",
        )
        return {"status": "passed", "exit_code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(cli_module, "execute_external_runner", _fake_execute)
    monkeypatch.setattr(cli_module.Path, "cwd", lambda: tmp_path)

    cli_module.main(["run", "--benchmark", "locomo", "--agent", "openclaw", "--entrypoint", "official_small"])

    env = captured["env"]
    assert env["MEMORY_BENCH_EXPECTED_OPENVIKING_VERSION"] == "v0.3.24"
    assert env["MEMORY_BENCH_EXPECTED_OPENCLAW_UPSTREAM"] == "https://github.com/openclaw/openclaw"
    assert env["MEMORY_BACKEND"] == "openviking"
    assert env["MEMORY_INTEGRATION"] == "backend_direct"
    assert env["RUN_DIR"].endswith("/runs/run-ext-version-env")


def test_external_runner_receives_version_override_env(monkeypatch, tmp_path: Path):
    from memory_bench_platform import cli as cli_module

    monkeypatch.chdir(tmp_path)

    captured = {}

    monkeypatch.setattr(
        cli_module,
        "_plan_from_args",
        lambda args: type(
            "Plan",
            (),
            {
                "run_id": "run-ext-version-override",
                "benchmark_id": args.benchmark,
                "agent_id": args.agent,
                "benchmark_version": None,
                "agent_version": None,
                "memory_backend": None,
                "hardware_profile": None,
            },
        )(),
    )
    monkeypatch.setattr(
        cli_module,
        "resolve_benchmark_entrypoint",
        lambda benchmark, entrypoint_id: type(
            "EntryPoint",
            (),
            {
                "entrypoint_id": "official_small",
                "entrypoint_kind": "external_runner",
                "command": ["bash", "dummy.sh"],
                "metadata": {},
            },
        )(),
    )

    def _fake_execute(entrypoint, env, cwd=None):
        captured["env"] = env
        output_dir = Path(env["OUTPUT_DIR"])
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "meta.json").write_text(
            json.dumps(
                {
                    "overall_accuracy": 1.0,
                    "total_correct": 1,
                    "total_graded": 1,
                    "total_questions": 1,
                    "accuracy_by_category": {},
                }
            ),
            encoding="utf-8",
        )
        (output_dir / "qa_results.csv").write_text(
            "question,expected_answer,response,category,result,input_tokens,output_tokens,cacheRead,cacheWrite,total_tokens\n"
            "q1,a1,r1,cat,CORRECT,1,1,0,0,2\n",
            encoding="utf-8",
        )
        return {"status": "passed", "exit_code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(cli_module, "execute_external_runner", _fake_execute)
    monkeypatch.setattr(cli_module.Path, "cwd", lambda: tmp_path)

    cli_module.main(
        [
            "run",
            "--benchmark",
            "locomo",
            "--agent",
            "openclaw",
            "--entrypoint",
            "official_small",
            "--version-override",
            "openviking=v0.3.24",
            "--version-override",
            "openclaw=v2026.4.8",
        ]
    )

    env = captured["env"]
    assert env["MEMORY_BENCH_EXPECTED_OPENVIKING_VERSION"] == "v0.3.24"
    assert env["MEMORY_BENCH_EXPECTED_OPENCLAW_VERSION"] == "v2026.4.8"


@pytest.mark.parametrize(
    ("attribution_status", "missing_traces", "expected_status"),
    [("exploratory", 2, "partial"), ("validated", 0, "passed")],
)
def test_production_replay_external_runner_builds_platform_archive(
    monkeypatch,
    tmp_path: Path,
    attribution_status: str,
    missing_traces: int,
    expected_status: str,
):
    from memory_bench_platform import cli as cli_module

    run_id = f"run-production-{attribution_status}"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_module, "ResourceMonitor", _Monitor)
    monkeypatch.setattr(
        cli_module,
        "_plan_from_args",
        lambda args: type(
            "Plan",
            (),
            {
                "run_id": run_id,
                "benchmark_id": args.benchmark,
                "agent_id": args.agent,
                "benchmark_version": None,
                "agent_version": None,
                "memory_backend": args.memory_backend,
                "hardware_profile": None,
            },
        )(),
    )
    monkeypatch.setattr(
        cli_module,
        "build_run_contract",
        lambda *args, **kwargs: {
            "selection": {
                "benchmark_id": "production-http-replay",
                "agent_id": "generic-cli",
                "memory_id": "openmem-memory",
                "memory_integration": "backend_direct",
                "memory_plugin_id": None,
            }
        },
    )
    monkeypatch.setattr(
        cli_module,
        "build_version_selection",
        lambda manifest, overrides=None: {
            "selection_mode": "latest_official_release_tag",
            "overridden": False,
            "targets": [],
        },
    )

    def _fake_execute(entrypoint, env, cwd=None):
        assert env["MEMORY_BACKEND"] == "openmem-memory"
        assert env["RUN_DIR"].endswith(f"/runs/{run_id}")
        output_dir = Path(env["OUTPUT_DIR"])
        output_dir.mkdir(parents=True)
        (output_dir / "production_replay_summary.json").write_text(
            json.dumps(
                {
                    "schema": "production-replay-summary/1",
                    "run_id": run_id,
                    "dataset_state": "complete",
                    "model_mode": "real-model",
                    "operations": {
                        "add": {"count": 1, "success": 1},
                        "search": {"count": 1, "success": 1},
                    },
                    "join_coverage": {
                        "client_requests": 2,
                        "matched_internal_traces": 2 - missing_traces,
                        "missing_internal_traces": missing_traces,
                        "duplicate_request_ids": 0,
                        "unmatched_internal_traces": 0,
                    },
                    "attribution_status": attribution_status,
                }
            ),
            encoding="utf-8",
        )
        events = [
            {
                "request_id": "add-1",
                "operation": "add",
                "status": "ok",
                "state": "completed",
            },
            {
                "request_id": "search-1",
                "operation": "search",
                "status": "ok",
                "state": "completed",
                "result_count": 1,
            },
        ]
        (output_dir / "request_events.jsonl").write_text(
            "\n".join(json.dumps(event) for event in events) + "\n",
            encoding="utf-8",
        )
        return {"status": "passed", "exit_code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(cli_module, "execute_external_runner", _fake_execute)
    cli_module.main(
        [
            "run",
            "--benchmark",
            "production-http-replay",
            "--entrypoint",
            "replay",
            "--agent",
            "generic-cli",
            "--memory-backend",
            "openmem-memory",
            "--data-path",
            str(tmp_path),
        ]
    )

    run_dir = tmp_path / "runs" / run_id
    for relative in (
        "records/external_entrypoint.json",
        "reports/summary.json",
        "reports/case_results.json",
        "reports/analysis.json",
        "reports/run_report.html",
    ):
        assert (run_dir / relative).is_file()
    summary = json.loads((run_dir / "reports/summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == expected_status


@pytest.mark.parametrize("mode", ["required", "best_effort"])
def test_mem0_sample_cli_passes_profiling_to_replay_runner(monkeypatch, tmp_path: Path, mode: str):
    from memory_bench_platform import cli as cli_module

    profile = tmp_path / "profiling.yaml"
    profile.write_text(f"schema: profiling/1\nmode: {mode}\ntargets: [memory]\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_module, "ResourceMonitor", _Monitor)
    monkeypatch.setattr(cli_module, "_plan_from_args", lambda args: type("Plan", (), {
        "run_id": "run-mem0-profile", "benchmark_id": args.benchmark,
        "agent_id": args.agent, "benchmark_version": None, "agent_version": None,
        "memory_backend": args.memory_backend, "hardware_profile": None,
    })())
    monkeypatch.setattr(cli_module, "build_run_contract", lambda *args, **kwargs: {
        "selection": {"benchmark_id": "production-mem0-sample", "agent_id": "generic-cli",
                      "memory_id": "mem0", "memory_integration": "backend_direct",
                      "memory_plugin_id": None}
    })
    monkeypatch.setattr(cli_module, "build_version_selection", lambda *args, **kwargs: {
        "selection_mode": "latest_official_release_tag", "overridden": False, "targets": []
    })

    class ReachedRunner(Exception):
        pass

    def _check_runner(entrypoint, env, cwd=None):
        assert entrypoint.entrypoint_id == "replay"
        assert env["MEMORY_BENCH_PROFILING_CONFIG"] == str(profile.resolve())
        raise ReachedRunner

    monkeypatch.setattr(cli_module, "execute_external_runner", _check_runner)
    with pytest.raises(ReachedRunner):
        cli_module.main(["run", "--benchmark", "production-mem0-sample",
                         "--entrypoint", "replay", "--agent", "generic-cli",
                         "--memory-backend", "mem0", "--data-path", str(tmp_path),
                         "--profiling-config", str(profile)])
