import json
from pathlib import Path
import runpy
import sqlite3
from types import SimpleNamespace

import pytest
import yaml
import zstandard

from memory_bench_platform import token_usage
from memory_bench_platform.deployment_config import Verify
from memory_bench_platform.deployment_env import expand_environment
from skills.agents.openclaw.scripts import openclaw_sessions as sessions
from skills.agents.openclaw.scripts.healthcheck import parse_version_tuple


KEY = "agent:main:qa:test"
SID = "b762c436-327b-4b83-b873-93fdde125808"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def store(tmp_path):
    folder = tmp_path / "state/agents/main/sessions"
    folder.mkdir(parents=True)
    (folder / "sessions.json").write_text(json.dumps({KEY: {"sessionId": "old"}}))
    database = folder.parent / "agent/openclaw-agent.sqlite"
    database.parent.mkdir()
    db = sqlite3.connect(database, isolation_level=None)
    try:
        yield folder, db
    finally:
        db.close()


def migrate(db):
    db.executescript("""
        CREATE TABLE session_nodes(session_key TEXT PRIMARY KEY, current_session_id TEXT);
        CREATE TABLE transcript_events(session_id TEXT, seq INTEGER, event_json TEXT, event_zstd BLOB);
    """)
    db.execute("INSERT INTO session_nodes VALUES (?, ?)", (KEY, SID))


def append(db, seq, compressed=False, sid=SID):
    text = json.dumps({"id": str(seq), "type": "message", "message": {
        "role": "assistant", "usage": {"input": 7, "output": 2, "totalTokens": 9}}})
    blob = zstandard.ZstdCompressor().compress(text.encode()) if compressed else None
    db.execute("INSERT INTO transcript_events VALUES (?, ?, ?, ?)", (sid, seq, None if blob else text, blob))


def test_legacy_with_unrelated_database(store):
    folder, db = store
    db.execute("CREATE TABLE unrelated(key TEXT)")
    assert sessions.lookup(folder, KEY) == "old"
    assert sessions.transcript(folder, "old") == folder / "old.jsonl"
    with pytest.raises(ValueError):
        sessions.transcript(folder, "../other")


def test_migrated_session_exact_key_and_event_order(store, tmp_path):
    folder, db = store
    migrate(db)
    assert sessions.lookup(folder, KEY) == SID
    assert sessions.lookup(folder, KEY[:-1]) is None
    assert sessions.transcript(folder, SID) is None
    append(db, 2, compressed=True)
    append(db, 1)
    append(db, 3, sid="other")
    path = sessions.transcript(folder, SID)
    assert [json.loads(line)["id"] for line in path.read_text().splitlines()] == ["1", "2"]
    assert not (folder / path.name).exists()
    memos = runpy.run_path(str(ROOT / "skills/memory_plugins/openclaw-memos-local/scripts/run_lifecycle.py"))
    assert memos["audit_session"](tmp_path, {"session_key": KEY}, {"session_id": SID})["session_id"] == SID
    with pytest.raises(ValueError, match="index mismatch"):
        memos["audit_session"](tmp_path, {"session_key": KEY}, {"session_id": "old"})
    db.execute("DELETE FROM session_nodes")
    assert sessions.lookup(folder, KEY) is None


@pytest.mark.parametrize("source", ["metadata", "environment"])
def test_explicit_jsonl_does_not_double_count_sqlite(store, tmp_path, monkeypatch, source):
    _, db = store
    migrate(db)
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "http")
    path = tmp_path / "explicit.jsonl"
    request = SimpleNamespace(metadata={"agent_id": "main", "session_key": KEY})
    if source == "metadata":
        request.metadata["session_jsonl"] = str(path)
    else:
        monkeypatch.setenv("OPENCLAW_SESSION_JSONL", str(path))
    before = token_usage._session_offsets(request)
    append(db, 1)
    event = db.execute("SELECT event_json FROM transcript_events").fetchone()[0]
    path.write_text(event + "\n")
    result = {"output": {"session_id": SID},
              "artifacts": [{"kind": "openclaw_session_jsonl", "path": str(path)}]}
    totals = []

    def capture(usage, **kwargs):
        if kwargs["source"] == "openclaw_session":
            totals.append(usage["totalTokens"])

    monkeypatch.setattr(token_usage, "record", capture)
    token_usage._collect_agent(request, result, before, False, "attempt", "openclaw")
    assert totals == [9]


@pytest.mark.parametrize("failed", [True, False])
def test_retry_accounts_only_new_sqlite_calls(store, tmp_path, monkeypatch, failed):
    folder, db = store
    migrate(db)
    append(db, 1)
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "http")
    request = SimpleNamespace(metadata={"agent_id": "main", "session_key": "qa:test"})
    before = token_usage._session_offsets(request)
    append(db, 2, compressed=True)
    result = {} if failed else {"artifacts": [{"kind": "openclaw_session_jsonl",
                                               "path": str(sessions.transcript(folder, SID))}]}
    if not failed:
        monkeypatch.setattr(sessions, "transcript", lambda *a, **kw: pytest.fail("duplicate export"))
    records = []
    monkeypatch.setattr(token_usage, "record", lambda *args, **kwargs: records.append(kwargs))
    token_usage._collect_agent(request, result, before, failed, "attempt", "openclaw")
    assert len(records) == 2
    assert records[0]["record_id"].endswith(":2")
    assert records[0]["outcome"] == ("failed" if failed else "succeeded")
    assert not records[1]["selected"]


def test_corrupt_event_preserves_response_usage(store, tmp_path, monkeypatch):
    _, db = store
    migrate(db)
    append(db, 1)
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "http")
    request = SimpleNamespace(metadata={"session_key": KEY})
    before = token_usage._session_offsets(request)
    db.execute("INSERT INTO transcript_events VALUES (?, 2, NULL, ?)", (SID, b"bad"))
    records = []
    monkeypatch.setattr(token_usage, "record", lambda usage, **kw: records.append(
        (kw["source"], kw["selected"], usage["total_tokens"])))
    result = {"raw": {"usage": {"total_tokens": 9}}}
    token_usage._collect_agent(request, result, before, False, "attempt", "openclaw")
    assert records == [("agent_response", True, 9)]


def test_unbound_gateway_skips_local_sessions(monkeypatch):
    from skills.agents.openclaw.scripts import run_task

    monkeypatch.setenv("OPENCLAW_STATE_DIR", "")
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "http")
    monkeypatch.setattr(sessions, "lookup", lambda *_: pytest.fail("unexpected local lookup"))
    request = SimpleNamespace(metadata={"session_key": KEY})
    assert token_usage._session_offsets(request) is None
    assert run_task._session_evidence({}, agent_id="main", gateway_key=KEY) == ("", [], "")


def test_openclaw_version_is_optional_only_for_openclaw():
    probe = Verify(command=["openclaw", "--version"], expected_version="auto")
    for raw in ("2026.6.9", "OpenClaw 2026.12.20 (23b5b23)", "v2026.12.20-2"):
        assert probe.accepts_version(raw, skill="openclaw")
        assert parse_version_tuple(raw)
        assert not probe.accepts_version(raw, skill="other")
    for raw in (None, "", "error 2026.6.9", "OpenClaw 2026.6.9 extra"):
        assert parse_version_tuple(raw or "") is None
        assert not probe.accepts_version(raw, skill="openclaw")
    probe.expected_version = "2026.6.9"
    assert probe.accepts_version("OpenClaw 2026.6.9 (abc)", skill="openclaw")
    assert not probe.accepts_version("OpenClaw 2026.12.20", skill="openclaw")


@pytest.mark.parametrize("path", sorted((ROOT.parent / "examples").glob("*-openclaw/deployment*.yaml")))
def test_template_version_override(path):
    agent = next(iter(yaml.safe_load(path.read_text())["agents"].values()))
    assert agent["isolate_gateway_config"] is True
    check = agent["verify"]
    assert expand_environment(check, lookup={}.get)["expected_version"] == "auto"
    env = {"OPENCLAW_EXPECTED_VERSION": "2026.6.9"}
    assert expand_environment(check, lookup=env.get)["expected_version"] == "2026.6.9"
    assert "--version" in check["command"][-1]


def test_jiuwen_reads_only_the_selected_agent(store, tmp_path):
    _, db = store
    migrate(db)
    append(db, 1, compressed=True)
    jiuwen = runpy.run_path(str(ROOT / "skills/memory_plugins/openclaw-jiuwenmemory/scripts/run_lifecycle.py"))
    result = {"status": "ok", "output": {"session_id": SID}}
    state = tmp_path / "state"
    assert jiuwen["transcript"](result, state, "main")[1][0]["role"] == "assistant"
    assert jiuwen["transcript"](result, state, "jiuwen-ingest") == (None, [])


@pytest.mark.parametrize("failed", [False, True])
def test_cli_uses_hashed_session_even_with_gateway_binding(store, tmp_path, monkeypatch, failed):
    folder, db = store
    migrate(db)
    append(db, 1)
    sid = sessions.session_id_from_key("qa:test")
    append(db, 1, sid=sid)
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("OPENCLAW_TRANSPORT", "cli")
    request = SimpleNamespace(metadata={"session_key": "qa:test"})
    before = token_usage._session_offsets(request)
    append(db, 2, compressed=True, sid=sid)
    append(db, 3)
    records = []
    monkeypatch.setattr(token_usage, "record", lambda *args, **kw: records.append(kw))
    result = {} if failed else {"output": {"session_id": sid}}
    token_usage._collect_agent(request, result, before, failed, "attempt", "openclaw")
    calls = [r for r in records if r["source"] == "openclaw_session"]
    assert [(r["session_id"], r["record_id"].split(":")[-1]) for r in calls] == [(sid, "2")]


@pytest.mark.parametrize("compressed", [False, True])
def test_snapshot_preserves_unicode_separators(store, compressed):
    folder, db = store
    migrate(db)
    event = {"message": {"role": "assistant", "content": "中文\x85a\u2028b\u2029c"}}
    text = json.dumps(event)
    blob = zstandard.ZstdCompressor().compress(text.encode()) if compressed else None
    db.execute("INSERT INTO transcript_events VALUES (?, 1, ?, ?)", (SID, None if blob else text, blob))
    lines = sessions.transcript(folder, SID).read_text().splitlines()
    assert [json.loads(line) for line in lines] == [event]


@pytest.mark.parametrize("keep_prefix", [False, True])
def test_external_snapshot_replacement(tmp_path, monkeypatch, keep_prefix):
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path / "state"))
    path = tmp_path / "explicit.jsonl"
    old = '{"id":"a","message":{"role":"assistant"}}\n'
    path.write_text(old)
    request = SimpleNamespace(metadata={"session_jsonl": str(path)})
    before = token_usage._session_offsets(request)
    replacement = tmp_path / "replacement"
    replacement.write_text((old if keep_prefix else old.replace('"a"', '"z"')) + old.replace('"a"', '"b"'))
    replacement.replace(path)
    records = []
    monkeypatch.setattr(token_usage, "record", lambda *args, **kw: records.append(kw))
    token_usage._collect_agent(request, {}, before, False, "attempt", "openclaw")
    ids = [r["record_id"].split(":")[-1] for r in records if r["source"] == "openclaw_session"]
    assert ids == (["b"] if keep_prefix else [])
