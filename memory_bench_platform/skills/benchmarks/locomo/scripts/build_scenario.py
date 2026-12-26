from __future__ import annotations

import argparse
import json
import re
from datetime import date, datetime
from pathlib import Path


def _session_keys(sample: dict) -> list[str]:
    conversation = sample.get("conversation", {})
    keys = [
        key
        for key, value in conversation.items()
        if key.startswith("session_")
        and not key.endswith("_date_time")
        and isinstance(value, list)
    ]
    return sorted(keys, key=lambda key: int(key.split("_")[1]))


def _question_date(sample: dict) -> str:
    """Use the last nonempty session, never the machine's current date."""
    conversation = sample.get("conversation", {})
    for key in reversed(_session_keys(sample)):
        if not conversation[key]:
            continue
        value = str(conversation.get(f"{key}_date_time") or "").strip()
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            match = re.fullmatch(r"(?:.+ on )?(\d{1,2}) ([A-Za-z]+), (\d{4})", value)
            if match:
                months = {name.lower(): number for number, name in enumerate(
                    ("January", "February", "March", "April", "May", "June",
                     "July", "August", "September", "October", "November", "December"), 1)}
                try:
                    return date(int(match[3]), months[match[2].lower()], int(match[1])).isoformat()
                except (ValueError, KeyError):
                    pass
        raise ValueError(f"LoCoMo sample {sample.get('sample_id')}: missing or invalid date for {key}: {value!r}")
    raise ValueError(f"LoCoMo sample {sample.get('sample_id')}: no nonempty session for question_date")


def _conversation_event(sample: dict, session_key: str) -> dict:
    conversation = sample.get("conversation", {})
    messages = []
    for turn in conversation.get(session_key, []):
        content = str(turn.get("text", ""))
        caption = turn.get("blip_caption")
        if isinstance(caption, str) and caption.strip():
            content += f" [shares {caption.strip()}]"
        messages.append(
            {
                "role": "user" if not messages else "assistant",
                "speaker": str(turn.get("speaker", "")),
                "content": content,
                "dia_id": str(turn.get("dia_id", "")),
            }
        )
    formatted_lines = [
        "LoCoMo conversation session for memory ingestion.",
        f"Speaker A: {conversation.get('speaker_a', '')}",
        f"Speaker B: {conversation.get('speaker_b', '')}",
        f"{session_key} @ {conversation.get(f'{session_key}_date_time', '')}",
    ]
    formatted_lines.extend(
        f"[{message['dia_id']}] {message['speaker']}: {message['content']}"
        for message in messages
    )
    return {
        "event_id": session_key,
        "type": "conversation",
        "timestamp": str(conversation.get(f"{session_key}_date_time", "")) or None,
        "payload": {
            "content": "\n".join(formatted_lines),
            "speaker_a": str(conversation.get("speaker_a", "")),
            "speaker_b": str(conversation.get("speaker_b", "")),
            "messages": messages,
        },
        "metadata": {"session_key": session_key},
    }


def build_scenario(data_path: Path) -> dict:
    raw = json.loads(data_path.read_text(encoding="utf-8"))
    samples = []
    for sample_index, sample in enumerate(raw):
        sample_id = str(sample.get("sample_id") or f"sample-{sample_index}")
        timeline = [
            _conversation_event(sample, session_key)
            for session_key in _session_keys(sample)
        ]
        question_date = _question_date(sample)
        questions = []
        for qa_index, qa in enumerate(sample.get("qa", []), start=1):
            category = str(qa.get("category", ""))
            if category == "5":
                continue
            questions.append(
                {
                    "question_id": f"q{qa_index}",
                    "question": str(qa.get("question", "")),
                    "reference": str(qa.get("answer", "")),
                    "category": category,
                    "metadata": {
                        "question_index": qa_index,
                        "question_date": question_date,
                        "question_date_source": "last_nonempty_session",
                    },
                }
            )
        timeline.append(
            {
                "event_id": "final-qa",
                "type": "checkpoint",
                "evaluation": {
                    "target": "qa_answer",
                    "profile": "llm_judge@1",
                    "primary_metric": "accuracy",
                    "questions": questions,
                },
            }
        )
        samples.append(
            {
                "sample_id": sample_id,
                "namespace_hint": sample_id,
                "timeline": timeline,
                "metadata": {
                    "sample_index": sample_index,
                    "session_count": len(timeline) - 1,
                    "question_count": len(questions),
                },
            }
        )

    return {
        "source_kind": "benchmark_scenario",
        "benchmark_id": "locomo",
        "requirements": {
            "history": {"multi_turn": True, "stateful_session": True},
            "memory": {"actions": ["ingest", "recall"]},
        },
        "evaluation": {
            "target": "qa_answer",
            "profile": "llm_judge@1",
            "primary_metric": "accuracy",
        },
        "samples": samples,
        "execution_spec": {
            "case_mode": "single_path",
            "max_parallel_steps": 1,
            "fail_fast": True,
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("data_path", nargs="?")
    args = parser.parse_args()
    if not args.data_path:
        raise SystemExit("LoCoMo data path is required; pass --data-path to memory-bench")
    data_path = Path(args.data_path)
    if not data_path.is_file():
        raise SystemExit(f"LoCoMo data file not found: {data_path}")
    print(json.dumps(build_scenario(data_path), ensure_ascii=False))
