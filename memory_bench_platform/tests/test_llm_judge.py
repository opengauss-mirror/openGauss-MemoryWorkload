from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError

import pytest

from memory_bench_platform import judges
from memory_bench_platform.answer_prompts import snapshot_prompts
from memory_bench_platform.judges import run_llm_judge
from memory_bench_platform.protocol import JudgeInput
from skills.benchmarks.locomo.scripts import score_predictions


class _FakeResponse:
    def __init__(self, payload: dict):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


def _input() -> JudgeInput:
    return JudgeInput(
        case_id="case-1",
        reference={
            "question": "When did Caroline attend the group?",
            "expected_answer": "7 May 2023",
            "expected_step_id": "answer-step",
        },
        step_results=[
            {
                "step_id": "answer-step",
                "structured_output": {"agent_answer": "Caroline attended on May 7, 2023."},
            }
        ],
    )


def test_llm_judge_uses_semantic_grade(monkeypatch):
    monkeypatch.delenv("MEMORY_BENCH_JUDGE_MAX_TOKENS", raising=False)
    monkeypatch.delenv("MEMORY_BENCH_JUDGE_USER_AGENT", raising=False)
    monkeypatch.setenv("TEST_JUDGE_KEY", "secret")
    monkeypatch.setenv("TEST_JUDGE_URL", "https://judge.example/v1")
    monkeypatch.setenv("TEST_JUDGE_MODEL", "judge-model")
    captured = {}

    def fake_urlopen(request, timeout):
        captured["user_agent"] = request.get_header("User-agent")
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return _FakeResponse(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "is_correct": "CORRECT",
                                    "reasoning": "The two date formats are equivalent.",
                                }
                            )
                        }
                    }
                ]
            }
        )

    result = run_llm_judge(
        "run-1",
        _input(),
        runtime_config={
            "profile": "locomo_qa@1",
            "api_format": "openai",
            "timeout_seconds": 12,
            "env": {
                "api_key": "TEST_JUDGE_KEY",
                "base_url": "TEST_JUDGE_URL",
                "model": "TEST_JUDGE_MODEL",
            },
        },
        urlopen=fake_urlopen,
    )

    assert result.passed is True
    assert result.label == "correct"
    assert result.rationale == "The two date formats are equivalent."
    assert captured["url"] == "https://judge.example/v1/chat/completions"
    assert 0 < captured["timeout"] <= 12
    assert "max_tokens" not in captured["body"]
    assert captured["body"]["model"] == "judge-model"
    assert captured["user_agent"] == "memory-bench/1"
    assert "7 May 2023" in captured["body"]["messages"][1]["content"]
    assert "May 7, 2023" in captured["body"]["messages"][1]["content"]


def test_llm_judge_supports_gateway_header_and_reasoning_token_budget(monkeypatch):
    monkeypatch.setenv("MEMORY_BENCH_JUDGE_API_KEY", "test-key")
    monkeypatch.setenv("MEMORY_BENCH_JUDGE_BASE_URL", "https://judge.example/v1")
    monkeypatch.setenv("MEMORY_BENCH_JUDGE_MODEL", "reasoning-model")
    monkeypatch.setenv("MEMORY_BENCH_JUDGE_USER_AGENT", "memory-bench/test")
    monkeypatch.setenv("MEMORY_BENCH_JUDGE_MAX_TOKENS", "2048")
    def opener(request, timeout):
        assert request.get_header("User-agent") == "memory-bench/test"
        assert json.loads(request.data)["max_tokens"] == 2048
        return _FakeResponse({"choices":[{"message":{"content":'{"is_correct":"CORRECT"}'}}]})
    result = run_llm_judge("run-1", _input(), runtime_config={"profile":"locomo_qa@1"}, urlopen=opener)
    assert result.passed is True


def test_llm_judge_does_not_fall_back_to_string_matching(monkeypatch):
    monkeypatch.delenv("MEMORY_BENCH_JUDGE_API_KEY", raising=False)
    monkeypatch.delenv("MEMORY_BENCH_JUDGE_BASE_URL", raising=False)
    monkeypatch.delenv("MEMORY_BENCH_JUDGE_MODEL", raising=False)

    result = run_llm_judge("run-1", _input())

    assert result.passed is None
    assert result.score is None
    assert result.label == "judge-config-missing"
    assert "MEMORY_BENCH_JUDGE_API_KEY" in result.rationale


def test_llm_judge_timeout_is_ungraded(monkeypatch):
    monkeypatch.setenv("TEST_JUDGE_KEY", "secret")
    monkeypatch.setenv("TEST_JUDGE_URL", "https://judge.example/v1")
    monkeypatch.setenv("TEST_JUDGE_MODEL", "judge-model")

    def fail_urlopen(request, timeout):
        del request, timeout
        raise TimeoutError("judge timed out")

    result = run_llm_judge(
        "run-1",
        _input(),
        runtime_config={
            "profile": "locomo_qa@1",
            "env": {
                "api_key": "TEST_JUDGE_KEY",
                "base_url": "TEST_JUDGE_URL",
                "model": "TEST_JUDGE_MODEL",
            }
        },
        urlopen=fail_urlopen,
    )

    assert result.passed is None
    assert result.score is None
    assert result.label == "judge-error"


def test_llm_judge_retries_transient_transport_failure(monkeypatch):
    monkeypatch.setenv("TEST_JUDGE_KEY", "secret")
    monkeypatch.setenv("TEST_JUDGE_URL", "https://judge.example/v1")
    monkeypatch.setenv("TEST_JUDGE_MODEL", "judge-model")
    calls = 0

    def opener(request, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise URLError("handshake timed out")
        return _FakeResponse({"choices": [{"message": {"content": '{"is_correct":"CORRECT"}'}}]})

    result = run_llm_judge(
        "run-1", _input(),
        runtime_config={"profile": "locomo_qa@1", "env": {
            "api_key": "TEST_JUDGE_KEY", "base_url": "TEST_JUDGE_URL", "model": "TEST_JUDGE_MODEL"}},
        urlopen=opener,
    )
    assert result.passed is True
    assert calls == 2
    assert result.retry_count == 1
    assert result.attempt_errors == ["URLError"]


def test_llm_judge_timeout_is_total_budget(monkeypatch):
    monkeypatch.setenv("TEST_JUDGE_KEY", "secret")
    monkeypatch.setenv("TEST_JUDGE_URL", "https://judge.example/v1")
    monkeypatch.setenv("TEST_JUDGE_MODEL", "judge-model")
    clock = {"now": 0.0}
    timeouts = []
    monkeypatch.setattr(judges.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(judges.time, "sleep", lambda seconds: clock.__setitem__("now", clock["now"] + seconds))

    def opener(request, timeout):
        timeouts.append(timeout)
        clock["now"] += timeout
        raise TimeoutError("judge timed out")

    result = run_llm_judge(
        "run-1", _input(), runtime_config={"profile": "locomo_qa@1", "timeout_seconds": 3,
            "env": {"api_key": "TEST_JUDGE_KEY", "base_url": "TEST_JUDGE_URL", "model": "TEST_JUDGE_MODEL"}},
        urlopen=opener,
    )
    assert timeouts == [3]
    assert result.label == "judge-error"
    assert result.retry_count == 0
    assert result.attempt_errors == ["TimeoutError"]


def test_longmemeval_prompt_uses_question_type(monkeypatch):
    monkeypatch.setenv("TEST_JUDGE_KEY", "secret")
    monkeypatch.setenv("TEST_JUDGE_URL", "https://judge.example/v1")
    monkeypatch.setenv("TEST_JUDGE_MODEL", "judge-model")
    captured = {}

    def fake_urlopen(request, timeout):
        del timeout
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return _FakeResponse(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"is_correct": "CORRECT", "reasoning": "Equivalent."}
                            )
                        }
                    }
                ]
            }
        )

    judge_input = _input().model_copy(deep=True)
    judge_input.reference["question_type"] = "knowledge-update"
    judge_input.reference["question_id"] = "q-update"
    result = run_llm_judge(
        "run-1",
        judge_input,
        runtime_config={
            "prompt_style": "longmemeval",
            "env": {
                "api_key": "TEST_JUDGE_KEY",
                "base_url": "TEST_JUDGE_URL",
                "model": "TEST_JUDGE_MODEL",
            },
        },
        urlopen=fake_urlopen,
    )

    assert result.passed is True
    assert "knowledge-update" in captured["body"]["messages"][1]["content"]


def test_retrieval_observation_is_judged(monkeypatch):
    monkeypatch.setenv("TEST_JUDGE_KEY", "secret")
    monkeypatch.setenv("TEST_JUDGE_URL", "https://judge.example/v1")
    monkeypatch.setenv("TEST_JUDGE_MODEL", "judge-model")
    captured = {}

    def fake_urlopen(request, timeout):
        del timeout
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return _FakeResponse({"choices": [{"message": {"content": '{"is_correct":"CORRECT","reasoning":"Evidence matches."}'}}]})

    judge_input = _input().model_copy(deep=True)
    judge_input.reference["evaluation_extractor"] = "evidence_text"
    judge_input.step_results[0]["structured_output"] = {
        "output": {"evidence_text": "Caroline attended on May 7, 2023."}
    }
    result = run_llm_judge(
        "run-1",
        judge_input,
        runtime_config={
            "profile": "locomo_qa@1",
            "env": {"api_key": "TEST_JUDGE_KEY", "base_url": "TEST_JUDGE_URL", "model": "TEST_JUDGE_MODEL"},
        },
        urlopen=fake_urlopen,
    )
    assert result.passed is True
    assert "May 7, 2023" in captured["body"]["messages"][1]["content"]


def test_unknown_judge_profile_is_not_treated_as_locomo(monkeypatch):
    monkeypatch.setenv("TEST_JUDGE_KEY", "secret")
    monkeypatch.setenv("TEST_JUDGE_URL", "https://judge.example/v1")
    monkeypatch.setenv("TEST_JUDGE_MODEL", "judge-model")
    result = run_llm_judge(
        "run-1",
        _input(),
        runtime_config={
            "profile": "unknown@1",
            "env": {"api_key": "TEST_JUDGE_KEY", "base_url": "TEST_JUDGE_URL", "model": "TEST_JUDGE_MODEL"},
        },
    )
    assert result.passed is None
    assert result.label == "judge-profile-invalid"


def test_legacy_score_cli_accepts_optional_data_path(monkeypatch, capsys):
    captured = {}

    def fake_score_run(run_dir):
        captured["run_dir"] = str(run_dir)
        return {"status": "ok"}

    monkeypatch.setattr(score_predictions, "score_run", fake_score_run)
    monkeypatch.setattr(sys, "argv", ["score_predictions.py", "runs/run-1", "data/locomo.json"])

    score_predictions.main()

    assert captured["run_dir"] == "runs/run-1"
    assert json.loads(capsys.readouterr().out) == {"status": "ok"}


@pytest.mark.parametrize("api_format", ["anthropic", "Anthropic", "  Anthropic  "])
def test_anthropic_snapshot_matches_judge_request(tmp_path, monkeypatch, api_format):
    monkeypatch.delenv("MEMORY_BENCH_JUDGE_MAX_TOKENS", raising=False)
    monkeypatch.setenv("MEMORY_BENCH_JUDGE_API_KEY", "test")
    monkeypatch.setenv("MEMORY_BENCH_JUDGE_BASE_URL", "https://judge.invalid/v1")
    monkeypatch.setenv("MEMORY_BENCH_JUDGE_MODEL", "test")
    config = {"profile": "locomo_qa@1", "api_format": api_format}
    manifest = SimpleNamespace(id="locomo", judging=config)
    snapshot_prompts(tmp_path, {"profile": "test", "template": "test"}, tmp_path, manifest, "test")
    snapshot = json.loads((tmp_path / "prompt_manifest.json").read_text())["models"]["judge"]
    body = {}

    def fake_urlopen(request, timeout):
        assert request.full_url == "https://judge.invalid/v1/messages"
        body.update(json.loads(request.data))
        verdict = json.dumps({"is_correct": "CORRECT", "reasoning": "Equivalent dates."})
        return _FakeResponse({"content": [{"type": "text", "text": verdict}]})

    result = run_llm_judge("run-1", _input(), runtime_config=config, urlopen=fake_urlopen)
    assert result.passed is True
    assert "temperature" not in body
    assert snapshot["temperature"] is None
    assert snapshot["max_tokens"] == body["max_tokens"] == 4096


def test_judge_budget_defaults_and_precedence(monkeypatch):
    monkeypatch.delenv("MEMORY_BENCH_JUDGE_MAX_TOKENS", raising=False)
    assert judges.judge_max_tokens({}) is None
    assert judges.judge_max_tokens({"api_format": "anthropic"}) == 4096
    monkeypatch.setenv("MEMORY_BENCH_JUDGE_MAX_TOKENS", "8192")
    assert judges.judge_max_tokens({}) == 8192
    assert judges.judge_max_tokens({"max_tokens": 512}) == 512


def test_locomo_rescore_uses_only_explicit_budget(monkeypatch, tmp_path):
    from unittest.mock import Mock

    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "case_results.json").write_text('[{"case_id":"q1"}]', encoding="utf-8")
    for key in ("LOCOMO_API_KEY", "LOCOMO_BASE_URL", "LOCOMO_METRIC_MODEL"):
        monkeypatch.setenv(key, "test")
    client = Mock()
    create = client.chat.completions.create
    create.return_value.choices = [Mock(message=Mock(content='{"is_correct":"CORRECT"}'))]
    monkeypatch.setattr(score_predictions, "OpenAI", Mock(return_value=client))

    monkeypatch.delenv("MEMORY_BENCH_JUDGE_MAX_TOKENS", raising=False)
    assert score_predictions.score_run(tmp_path)["overall_accuracy"] == 1.0
    assert "max_tokens" not in create.call_args.kwargs
    monkeypatch.setenv("MEMORY_BENCH_JUDGE_MAX_TOKENS", "2048")
    score_predictions.score_run(tmp_path)
    assert create.call_args.kwargs["max_tokens"] == 2048


@pytest.mark.parametrize("benchmark", ["locomo", "longmemeval"])
@pytest.mark.parametrize("missing", ["API_KEY", "BASE_URL", "SDK"])
def test_rescore_without_judge_reports_zero_coverage(tmp_path, monkeypatch, benchmark, missing):
    from unittest.mock import Mock
    from skills.benchmarks.longmemeval.scripts import score_predictions as longmemeval

    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "case_results.json").write_text('[{"case_id":"q1"},{"case_id":"q2"}]')
    refs = tmp_path / "refs.json"
    refs.write_text("[]")
    for key in ("API_KEY", "BASE_URL", "METRIC_MODEL"):
        monkeypatch.setenv(f"{benchmark.upper()}_{key}", "" if key == missing else "test")
    factory = Mock()
    scorer = score_predictions if benchmark == "locomo" else longmemeval
    monkeypatch.setattr(scorer, "OpenAI", None if missing == "SDK" else factory)
    if benchmark == "locomo":
        result = scorer.score_run(tmp_path)
        assert Path(result["csv_path"]).is_file()
    else:
        result = scorer.score_run(tmp_path, refs)
        assert Path(result["artifacts"][0]["path"]).is_file()
    factory.assert_not_called()
    assert result["reason"] == ("missing_openai_sdk" if missing == "SDK" else "missing_judge_config")
    assert result["status"] == "invalid"
    assert result["total_scored"] == 0
    assert result["total_ungraded"] == 2
    assert result["evaluation_coverage"] == 0.0
    assert result["overall_accuracy"] is None


@pytest.mark.parametrize("benchmark", ["locomo", "longmemeval"])
@pytest.mark.parametrize("count, status", [(0, "invalid"), (1, "partial"), (2, "ok")])
def test_rescore_coverage_counts_archived_qa_cases(tmp_path, monkeypatch, benchmark, count, status):
    from unittest.mock import Mock
    from skills.benchmarks.longmemeval.scripts import score_predictions as longmemeval

    records, reports = tmp_path / "records", tmp_path / "reports"
    records.mkdir()
    reports.mkdir()
    cases = [
        {"case_id": "setup", "judge_mode": "none"},
        {"case_id": "search", "reference": {"evaluation_target": "retrieval"}},
        {"case_id": "disabled", "judge_mode": "none", "reference": {"evaluation_target": "qa_answer"}},
    ]
    refs = []
    for qid in ("Q_1", "Q_2"):
        cases.append({"case_id": "case-" + qid, "reference": {
            "evaluation_target": "qa_answer", "question_id": qid, "question": qid, "expected_answer": "A"}})
        refs.append({"question_id": qid, "question_type": "multi-session", "question": qid, "answer": "A"})
    (records / "cases.json").write_text(json.dumps(cases))
    data = tmp_path / "ref.json"
    data.write_text(json.dumps(refs))
    rows = [{"case_id": "case-" + q, "question": q, "expected_answer": "A", "response": q}
            for q in ("Q_2", "Q_1")[:count]]
    (reports / "case_results.json").write_text(json.dumps(rows + [{"case_id": "search"}, {"case_id": "orphan"}]))

    for suffix in ("BASE_URL", "API_KEY", "METRIC_MODEL"):
        monkeypatch.setenv(f"{benchmark.upper()}_{suffix}", "test")
    locomo = benchmark == "locomo"
    scorer = score_predictions if locomo else longmemeval
    client = Mock()
    create = client.chat.completions.create
    reply = '{"is_correct":"CORRECT"}' if locomo else "Yes"
    create.return_value.choices = [SimpleNamespace(message=SimpleNamespace(content=reply))]
    monkeypatch.setattr(scorer, "OpenAI", lambda **kwargs: client)
    result = scorer.score_run(tmp_path) if locomo else scorer.score_run(tmp_path, data)
    assert result["status"] == status
    assert result["total_scored"] == create.call_count == count
    assert result["total_ungraded"] == 2 - count
    assert result["evaluation_coverage"] == count / 2
    assert result["overall_accuracy"] == (1.0 if count else None)
    if locomo:
        details = json.loads((reports / "locomo_qa_results.scored.json").read_text())
        assert [row["case_id"] for row in details] == ["case-Q_1", "case-Q_2"]
    else:
        exported = [json.loads(line) for line in Path(result["eval_results_path"]).read_text().splitlines()]
        assert [row["question_id"] for row in exported] == ["Q_1", "Q_2"]
        details = [row["autoeval_label"] for row in exported]
    for row in details[:2 - count]:
        assert row["error"] == "missing_result"
        assert row["result" if locomo else "label"] is None


@pytest.mark.parametrize("benchmark", ["locomo", "longmemeval"])
@pytest.mark.parametrize("archived, configured, env_limit, expected", [
    (None, None, None, None), (None, None, "2048", 2048),
    (None, 512, "2048", 512), (None, 0, "2048", 2048),
    ({}, 512, "2048", 512),
    ({"max_tokens": 0}, 512, "2048", 512),
    ({"max_tokens": 512}, None, "2048", 512),
    ({"max_tokens": 512}, 1024, "2048", 512),
])
def test_rescore_request_matches_judge_budget(
    tmp_path, monkeypatch, benchmark, archived, configured, env_limit, expected
):
    from memory_bench_platform import integration

    if archived is not None:
        records = tmp_path / "records"
        records.mkdir()
        (records / "run_contract.json").write_text(json.dumps({"judge_runtime": archived}))
    manifest = integration.get_benchmark_manifest(benchmark).model_copy(deep=True)
    if configured is not None:
        manifest.judging["max_tokens"] = configured
    monkeypatch.setattr(integration, "get_benchmark_manifest", lambda _: manifest)
    key = "MEMORY_BENCH_JUDGE_MAX_TOKENS"
    if env_limit is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, env_limit)
    for suffix in ("BASE_URL", "API_KEY", "METRIC_MODEL"):
        monkeypatch.setenv(f"{benchmark.upper()}_{suffix}", "test")
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "case_results.json").write_text('[{"case_id":"q1","question":"Q","response":"A"}]')
    data = tmp_path / "reference.json"
    data.write_text('[{"question_id":"q1","question_type":"multi-session","question":"Q","answer":"A"}]')

    # Exercise the real scorer subprocess, replacing only the network client.
    monkeypatch.setenv("PYTHONPATH", str(tmp_path), prepend=os.pathsep)
    (tmp_path / "openai.py").write_text("""
import json
import os
from pathlib import Path
from types import SimpleNamespace as Obj

def OpenAI(**kwargs):
    def create(**request):
        request["inherited_limit"] = os.getenv("MEMORY_BENCH_JUDGE_MAX_TOKENS")
        Path(__file__).with_name("request.json").write_text(json.dumps(request))
        content = 'yes' if len(request['messages']) == 1 else '{"is_correct":"CORRECT"}'
        return Obj(choices=[Obj(message=Obj(content=content))])
    return Obj(chat=Obj(completions=Obj(create=create)))
""")
    result = integration.score_benchmark_run(benchmark, tmp_path, str(data))
    assert result["overall_accuracy"] == 1.0
    request = json.loads((tmp_path / "request.json").read_text())
    assert request["inherited_limit"] == env_limit
    if expected is None:
        assert "max_tokens" not in request
    else:
        assert request["max_tokens"] == expected
