from __future__ import annotations

import csv
import json
import os
import sys
from pathlib import Path
from typing import Any

from memory_bench_platform.judges import load_qa_results, scorer_reply, scorer_token_options, scoring_coverage

try:
    from openai import OpenAI
except Exception:  # pragma: no cover
    OpenAI = None


SYSTEM_PROMPT = "You are an expert grader that determines if answers to questions match a gold standard answer"


def get_locomo_prompt(question: str, gold_answer: str, response: str) -> str:
    return f"""Your task is to label an answer to a question as 'CORRECT' or 'WRONG'. You will be given the following data:
    (1) a question,
    (2) a 'gold' (ground truth) answer,
    (3) a generated answer
which you will score as CORRECT/WRONG.

For time related questions, the gold answer will be a specific date, month, year, etc. The generated answer might be much longer or use relative time references (like "last Tuesday" or "next month"), but you should be generous with your grading - as long as it refers to the same date or time period as the gold answer, it should be counted as CORRECT. Even if the format differs (e.g., "May 7th" vs "7 May"), consider it CORRECT if it's the same date.

Question: {question}
Gold answer: {gold_answer}
Generated answer: {response}

Respond with JSON only: {{"is_correct": "CORRECT" or "WRONG", "reasoning": "your explanation"}}"""


def export_locomo_case_results_to_csv(run_dir: Path) -> Path:
    return _write_csv(run_dir, load_qa_results(run_dir))


def _qa_row(case: dict[str, Any]) -> dict[str, str]:
    def text(key: str) -> str:
        value = case.get(key)
        return "" if value is None else str(value)

    return {
        "case_id": str(case["case_id"]),
        "question": text("question"),
        "expected": text("expected_answer"),
        "response": text("response"),
    }


def _write_csv(run_dir: Path, rows: list[dict[str, Any]]) -> Path:
    out_path = run_dir / "reports" / "locomo_qa_results.csv"
    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["case_id", "question", "expected", "response", "category"])
        writer.writeheader()
        for row in rows:
            writer.writerow({**_qa_row(row), "category": row.get("category", "")})
    return out_path


def _parse_grade(content: str) -> tuple[str | None, str]:
    start = content.find("{")
    end = content.rfind("}")
    if start < 0 or end <= start:
        return None, ""
    try:
        result = json.loads(content[start:end + 1])
    except json.JSONDecodeError:
        return None, ""
    grade = str(result.get("is_correct", "")).strip().upper()
    if grade not in ("CORRECT", "WRONG"):
        return None, ""
    return grade, str(result.get("reasoning") or "")


def score_run(run_dir: Path) -> dict[str, Any]:
    cases = load_qa_results(run_dir)
    csv_path = _write_csv(run_dir, cases)
    api_key = os.environ.get("LOCOMO_API_KEY", "")
    base_url = os.environ.get("LOCOMO_BASE_URL", "")
    model = os.environ.get("LOCOMO_METRIC_MODEL", "")
    if not (api_key and base_url and model and OpenAI is not None):
        return {
            **scoring_coverage(len(cases), 0),
            "overall_accuracy": None,
            "reason": "missing_judge_config" if OpenAI is not None else "missing_openai_sdk",
            "csv_path": str(csv_path),
        }

    client = OpenAI(api_key=api_key, base_url=base_url)
    results = []
    token_options = scorer_token_options(run_dir)
    for case in cases:
        row = _qa_row(case)
        if case.get("missing_result"):
            results.append({**row, "result": None, "reasoning": "", "error": "missing_result"})
            continue
        prompt = get_locomo_prompt(row["question"], row["expected"], row["response"])
        completion = client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
            temperature=0,
            **token_options,
        )
        content, error = scorer_reply(completion)
        grade, reason = (None, "") if error else _parse_grade(content)
        results.append({**row, "result": grade, "reasoning": reason})
        if grade is None:
            results[-1].update(error=error or "unparseable_judge_verdict", judge_response=content)
    out_path = run_dir / "reports" / "locomo_qa_results.scored.json"
    out_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    grades = [row["result"] for row in results if row["result"] is not None]
    return {
        **scoring_coverage(len(results), len(grades)),
        "csv_path": str(csv_path),
        "scored_path": str(out_path),
        "overall_accuracy": round(grades.count("CORRECT") / len(grades), 4) if grades else None,
        "scoring_mode": "llm",
    }


def main() -> None:
    if len(sys.argv) not in {2, 3}:
        raise SystemExit("Usage: score_predictions.py RUN_DIR [DATA_PATH]")
    print(json.dumps(score_run(Path(sys.argv[1])), ensure_ascii=False))


if __name__ == "__main__":
    main()
