from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from memory_bench_platform.judges import load_qa_results, scorer_reply, scorer_token_options, scoring_coverage

try:
    from openai import OpenAI
except Exception:  # pragma: no cover - optional dependency at runtime
    OpenAI = None


def _hypotheses(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "question_id": row.get("question_id", str(row["case_id"])),
            "hypothesis": row.get("response", ""),
        }
        for row in results
    ]


def _write_hypotheses(run_dir: Path, hypotheses: list[dict[str, Any]]) -> Path:
    out_path = run_dir / "reports" / "longmemeval_hypotheses.jsonl"
    with out_path.open("w", encoding="utf-8") as handle:
        for row in hypotheses:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return out_path


def export_hypotheses_from_case_results(run_dir: Path) -> Path:
    return _write_hypotheses(run_dir, _hypotheses(load_qa_results(run_dir)))


def get_anscheck_prompt(task: str, question: str, answer: str, response: str, abstention: bool = False) -> str:
    if not abstention:
        if task in ["single-session-user", "single-session-assistant", "multi-session"]:
            template = "I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response is equivalent to the correct answer or contains all the intermediate steps to get the correct answer, you should also answer yes. If the response only contains a subset of the information required by the answer, answer no. \\n\\nQuestion: {}\\n\\nCorrect Answer: {}\\n\\nModel Response: {}\\n\\nIs the model response correct? Answer yes or no only."
            return template.format(question, answer, response)
        if task == "temporal-reasoning":
            template = "I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response is equivalent to the correct answer or contains all the intermediate steps to get the correct answer, you should also answer yes. If the response only contains a subset of the information required by the answer, answer no. In addition, do not penalize off-by-one errors for the number of days. If the question asks for the number of days/weeks/months, etc., and the model makes off-by-one errors (e.g., predicting 19 days when the answer is 18), the model's response is still correct. \\n\\nQuestion: {}\\n\\nCorrect Answer: {}\\n\\nModel Response: {}\\n\\nIs the model response correct? Answer yes or no only."
            return template.format(question, answer, response)
        if task == "knowledge-update":
            template = "I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response contains some previous information along with an updated answer, the response should be considered as correct as long as the updated answer is the required answer.\\n\\nQuestion: {}\\n\\nCorrect Answer: {}\\n\\nModel Response: {}\\n\\nIs the model response correct? Answer yes or no only."
            return template.format(question, answer, response)
        if task == "single-session-preference":
            template = "I will give you a question, a rubric for desired personalized response, and a response from a model. Please answer yes if the response satisfies the desired response. Otherwise, answer no. The model does not need to reflect all the points in the rubric. The response is correct as long as it recalls and utilizes the user's personal information correctly.\\n\\nQuestion: {}\\n\\nRubric: {}\\n\\nModel Response: {}\\n\\nIs the model response correct? Answer yes or no only."
            return template.format(question, answer, response)
        raise NotImplementedError(task)
    template = "I will give you an unanswerable question, an explanation, and a response from a model. Please answer yes if the model correctly identifies the question as unanswerable. The model could say that the information is incomplete, or some other information is given but the asked information is not.\\n\\nQuestion: {}\\n\\nExplanation: {}\\n\\nModel Response: {}\\n\\nDoes the model correctly identify the question as unanswerable? Answer yes or no only."
    return template.format(question, answer, response)


def parse_verdict(content: str) -> bool | None:
    # Only the leading verdict counts. Explanations may themselves contain "yes".
    match = re.match(r"^(yes|no)(?=$|[^\S\n]*[.,:;!。！，：；–—\n-])", content.strip(), re.IGNORECASE)
    return match.group(1).lower() == "yes" if match else None


def score_run(run_dir: Path, ref_path: Path) -> dict[str, Any]:
    cases = load_qa_results(run_dir)
    hypotheses = _hypotheses(cases)
    hypotheses_path = _write_hypotheses(run_dir, hypotheses)
    references = json.loads(ref_path.read_text(encoding="utf-8"))
    qid2ref = {str(item["question_id"]): item for item in references}
    autoeval_rows = []
    api_key = os.environ.get("LONGMEMEVAL_API_KEY", "")
    base_url = os.environ.get("LONGMEMEVAL_BASE_URL", "")
    metric_model = os.environ.get("LONGMEMEVAL_METRIC_MODEL", "custom")
    if not (api_key and base_url and metric_model and OpenAI is not None):
        return {
            **scoring_coverage(len(cases), 0),
            "overall_accuracy": None,
            "reason": "missing_judge_config" if OpenAI is not None else "missing_openai_sdk",
            "primary_metric": "accuracy",
            "metrics": [],
            "artifacts": [{"path": str(hypotheses_path), "kind": "hypotheses"}],
        }
    client = OpenAI(api_key=api_key, base_url=base_url)
    token_options = scorer_token_options(run_dir)
    for case, row in zip(cases, hypotheses, strict=True):
        verdict = {"model": metric_model, "label": None}
        autoeval_rows.append({**row, "autoeval_label": verdict})
        if case.get("missing_result"):
            verdict["error"] = "missing_result"
            continue
        ref = qid2ref.get(row["question_id"])
        if ref is None or ref.get("answer") is None or not str(ref["answer"]).strip():
            verdict["error"] = "missing_reference"
            continue
        prompt = get_anscheck_prompt(
            ref["question_type"],
            ref["question"],
            ref["answer"],
            str(row["hypothesis"]),
            abstention="_abs" in row["question_id"],
        )
        completion = client.chat.completions.create(
            model=metric_model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0,
            **token_options,
        )
        content, error = scorer_reply(completion)
        verdict["label"] = None if error else parse_verdict(content)
        if verdict["label"] is None:
            verdict.update(error=error or "unparseable_judge_verdict", response=content)
    eval_path = run_dir / "reports" / "longmemeval_hypotheses.jsonl.eval-results-custom"
    with eval_path.open("w", encoding="utf-8") as handle:
        for row in autoeval_rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    labels = [row["autoeval_label"]["label"] for row in autoeval_rows]
    ungraded = labels.count(None)
    correct = labels.count(True)
    total = len(labels) - ungraded
    accuracy = round(correct / total, 4) if total else None
    return {
        **scoring_coverage(len(labels), total),
        "primary_metric": "accuracy",
        "metrics": [
            {
                "name": "accuracy",
                "value": accuracy,
                "scope": "run",
                "unit": "ratio",
                "direction": "higher_is_better",
            }
        ] if total else [],
        "artifacts": [
            {"path": str(hypotheses_path), "kind": "hypotheses"},
            {"path": str(eval_path), "kind": "judge_results"},
        ],
        "hypotheses_path": str(hypotheses_path),
        "eval_results_path": str(eval_path),
        "overall_accuracy": accuracy,
        "scoring_mode": "llm",
    }


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("Usage: score_predictions.py RUN_DIR REF_JSON")
    result = score_run(Path(sys.argv[1]), Path(sys.argv[2]))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
