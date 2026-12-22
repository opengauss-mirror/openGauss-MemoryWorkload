import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from skills.benchmarks.longmemeval.scripts import score_predictions

from skills.benchmarks.longmemeval.scripts.score_predictions import (
    export_hypotheses_from_case_results,
    get_anscheck_prompt,
)


def test_export_hypotheses_from_case_results_writes_jsonl(tmp_path: Path):
    run_dir = tmp_path / "run"
    (run_dir / "reports").mkdir(parents=True)
    (run_dir / "reports" / "case_results.json").write_text(
        json.dumps(
            [
                {
                    "case_id": "q-001",
                    "response": "answer one",
                },
                {
                    "case_id": "q-002",
                    "response": "answer two",
                },
            ]
        ),
        encoding="utf-8",
    )

    out_path = export_hypotheses_from_case_results(run_dir)
    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[0]) == {"question_id": "q-001", "hypothesis": "answer one"}
    assert json.loads(lines[1]) == {"question_id": "q-002", "hypothesis": "answer two"}


def test_get_anscheck_prompt_handles_temporal_reasoning():
    prompt = get_anscheck_prompt(
        "temporal-reasoning",
        "When did I switch jobs?",
        "In March 2024.",
        "You switched jobs in March 2024.",
    )
    assert "off-by-one errors" in prompt
    assert "When did I switch jobs?" in prompt



@pytest.mark.parametrize("reply, expected", [
    ("No. The response says yesterday, which is the wrong date.", False),
    ("No. The answer is not yes.", False),
    (" no ", False),
    ("YES", True),
    ("Yes, the date matches.", True),
    ("Yes – the date matches.", True),
    ("No—the date is wrong.", False),
    ("No : wrong.", False),
    ("No - the date is wrong.", False),
    ("yesterday", None),
    ("yes/no", None),
    ("yes / no", None),
    ("No verdict available", None),
    ("unclear", None),
    ("", None),
])
def test_parse_explicit_verdict(reply, expected):
    assert score_predictions.parse_verdict(reply) is expected


@pytest.mark.parametrize("replies, status, accuracy, ungraded", [
    (["Yes", "No - the date is wrong."], "ok", 0.5, 0),
    (["yes", "No. They said yesterday.", "unclear"], "partial", 0.5, 1),
    ([""], "invalid", None, 1),
    (["yes", "No - unfinished"], "partial", 1.0, 1),
])
def test_score_run_verdict_coverage(tmp_path, monkeypatch, replies, status, accuracy, ungraded):
    reports = tmp_path / "reports"
    reports.mkdir()
    ids = [str(i) for i in range(len(replies))]
    (reports / "case_results.json").write_text(json.dumps([{"case_id": q} for q in ids]))
    refs = tmp_path / "refs.json"
    refs.write_text(json.dumps([
        {"question_id": q, "question_type": "multi-session", "question": "Q", "answer": "A"} for q in ids
    ]))
    monkeypatch.setenv("LONGMEMEVAL_BASE_URL", "http://judge.invalid")
    monkeypatch.setenv("LONGMEMEVAL_API_KEY", "test")
    client = Mock()
    client.chat.completions.create.side_effect = [
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=r),
                        finish_reason="length" if r == "No - unfinished" else "stop")]) for r in replies
    ]
    monkeypatch.setattr(score_predictions, "OpenAI", lambda **kwargs: client)
    result = score_predictions.score_run(tmp_path, refs)
    assert result["status"] == status
    assert result["total_ungraded"] == ungraded
    assert result["total_scored"] == len(replies) - ungraded
    assert result["evaluation_coverage"] == (len(replies) - ungraded) / len(replies)
    assert result["overall_accuracy"] == accuracy
    rows = Path(result["eval_results_path"]).read_text().splitlines()
    last = json.loads(rows[-1])
    assert last["question_id"] == ids[-1]
    if ungraded:
        assert last["autoeval_label"]["label"] is None
        expected = "judge_truncated" if replies[-1] == "No - unfinished" else "unparseable_judge_verdict"
        assert last["autoeval_label"]["error"] == expected
    else:
        assert last["autoeval_label"]["label"] is False


@pytest.mark.parametrize("matched, status", [(2, "ok"), (1, "partial"), (0, "invalid")])
def test_rescore_matches_archived_question_ids_and_accounts_for_missing_refs(tmp_path, monkeypatch, matched, status):
    reports = tmp_path / "reports"
    reports.mkdir()
    records = tmp_path / "records"
    records.mkdir()
    cases = [
        {"case_id": "q-1-abs-q-1-abs", "reference": {"question_id": "Q_1_abs"}},
        {"case_id": "legacy-id", "reference": {}},
    ]
    (records / "cases.json").write_text(json.dumps(cases))
    (reports / "case_results.json").write_text(json.dumps([
        {"case_id": c["case_id"], "response": "answer"} for c in cases
    ]))
    ids = ["Q_1_abs", "legacy-id"]
    refs = tmp_path / "refs.json"
    refs.write_text(json.dumps([
        {"question_id": q, "question_type": "multi-session", "question": "Q", "answer": "A"}
        for q in ids[:matched]
    ]))
    monkeypatch.setenv("LONGMEMEVAL_BASE_URL", "http://judge.invalid")
    monkeypatch.setenv("LONGMEMEVAL_API_KEY", "test")
    client = Mock()
    create = client.chat.completions.create
    create.return_value.choices = [SimpleNamespace(message=SimpleNamespace(content="yes"))]
    monkeypatch.setattr(score_predictions, "OpenAI", lambda **kwargs: client)

    result = score_predictions.score_run(tmp_path, refs)
    assert result["status"] == status
    assert result["total_scored"] == create.call_count == matched
    assert result["total_ungraded"] == 2 - matched
    assert result["overall_accuracy"] == (1.0 if matched else None)
    for path in ("hypotheses_path", "eval_results_path"):
        rows = [json.loads(line) for line in Path(result[path]).read_text().splitlines()]
        assert [row["question_id"] for row in rows] == ids
    for row in rows[matched:]:
        assert row["autoeval_label"]["label"] is None
        assert row["autoeval_label"]["error"] == "missing_reference"
