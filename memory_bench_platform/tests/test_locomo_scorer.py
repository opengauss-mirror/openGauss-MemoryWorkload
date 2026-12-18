import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from skills.benchmarks.locomo.scripts import score_predictions

from skills.benchmarks.locomo.scripts.score_predictions import (
    export_locomo_case_results_to_csv,
    get_locomo_prompt,
)


def test_export_locomo_case_results_to_csv_writes_expected_columns(tmp_path: Path):
    run_dir = tmp_path / "run"
    (run_dir / "reports").mkdir(parents=True)
    (run_dir / "reports" / "case_results.json").write_text(
        json.dumps(
            [
                {
                    "case_id": "conv-1-q1",
                    "question": "When did Alice go?",
                    "expected_answer": "7 May 2023",
                    "response": "Yesterday relative to 8 May 2023.",
                    "category": "2",
                }
            ]
        ),
        encoding="utf-8",
    )
    out_path = export_locomo_case_results_to_csv(run_dir)
    text = out_path.read_text(encoding="utf-8")
    assert "question,expected,response,category" in text
    assert "When did Alice go?" in text


def test_get_locomo_prompt_mentions_relative_dates_are_acceptable():
    prompt = get_locomo_prompt(
        "When did Alice go?",
        "7 May 2023",
        "Yesterday relative to 8 May 2023.",
    )
    assert "relative time references" in prompt
    assert "same date" in prompt


@pytest.mark.parametrize("replies, status, accuracy, graded", [
    ([('{"is_correct":"WRONG"}', "stop")], "ok", 0.0, 1),
    ([('{"is_correct":"CORRECT"}', "stop"), ('{"is_correct":"COR', "length"),
      ('{bad}', "stop"), ('{"is_correct":"WRONG"}', "stop")], "partial", 0.5, 2),
    ([('{"is_correct":"CORRECT"}', "length"), ("", "stop"), ("{}", "stop"),
      ('{"is_correct":"unclear"}', "stop"), (None, None)], "invalid", None, 0),
])
def test_rescore_keeps_ungraded_cases_out_of_accuracy(tmp_path, monkeypatch, replies, status, accuracy, graded):
    reports = tmp_path / "reports"
    reports.mkdir()
    cases = [{"case_id": str(i), "response": "A"} for i in range(len(replies))]
    (reports / "case_results.json").write_text(json.dumps(cases))
    for key in ("LOCOMO_BASE_URL", "LOCOMO_API_KEY", "LOCOMO_METRIC_MODEL"):
        monkeypatch.setenv(key, "test")
    client = Mock()
    client.chat.completions.create.side_effect = [
        SimpleNamespace(choices=[] if text is None else [
            SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=finish)
        ]) for text, finish in replies
    ]
    monkeypatch.setattr(score_predictions, "OpenAI", lambda **kwargs: client)
    result = score_predictions.score_run(tmp_path)
    assert result["status"] == status
    assert result["overall_accuracy"] == accuracy
    assert result["total_scored"] == graded
    assert result["total_ungraded"] == len(cases) - graded
    assert result["evaluation_coverage"] == graded / len(cases)
    rows = json.loads(Path(result["scored_path"]).read_text())
    assert len(rows) == client.chat.completions.create.call_count == len(cases)
    for row, (text, finish) in zip(rows, replies):
        if finish == "length":
            assert row["result"] is None
            assert row["error"] == "judge_truncated"
            assert row["judge_response"] == text
        elif row["result"] is None:
            assert row["error"] == "unparseable_judge_verdict"
