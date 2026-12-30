"""Read an agent's native OpenClaw session store, independent of the release tag."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

SNAPSHOT_DIR = ".memory-bench-transcripts"


def session_id_from_key(session_key: str) -> str:
    digest = hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:32]
    return f"{digest[:8]}-{digest[8:12]}-{digest[12:16]}-{digest[16:20]}-{digest[20:]}"


@contextmanager
def _store(folder: Path):
    # A legacy Gateway may also have an agent DB for unrelated features.
    database = folder.parent / "agent" / "openclaw-agent.sqlite"
    if not database.is_file():
        yield None, set()
        return
    import sqlite3

    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            yield db, tables
    except sqlite3.Error as exc:
        raise ValueError(f"Cannot read OpenClaw session store {database}: {exc}") from exc


def lookup(folder: Path, key: str) -> str | None:
    """None means absent. Never match a substring or fall back to a stale migrated key."""
    with _store(folder) as (db, tables):
        if "session_nodes" in tables:
            row = db.execute("SELECT current_session_id FROM session_nodes WHERE session_key=?", (key,)).fetchone()
            return (row[0] or "") if row else None
    index = folder / "sessions.json"
    if not index.is_file():
        return None
    entry = json.loads(index.read_text(encoding="utf-8")).get(key)
    return None if entry is None else str(entry.get("sessionId") or "")


def _events(db, sid):
    columns = {r[1] for r in db.execute("PRAGMA table_info(transcript_events)")}
    blob = "event_zstd" if "event_zstd" in columns else "NULL"
    for text, compressed in db.execute(
        f"SELECT event_json, {blob} FROM transcript_events WHERE session_id=? ORDER BY seq", (sid,)
    ):
        if text is None:
            if not compressed:
                raise ValueError("Missing OpenClaw transcript event")
            import zstandard

            try:
                text = zstandard.ZstdDecompressor().decompress(compressed, max_output_size=64 << 20).decode()
            except zstandard.ZstdError as exc:
                raise ValueError("Invalid compressed OpenClaw transcript event") from exc
        # Keep one event per line even for consumers using str.splitlines().
        line = json.dumps(json.loads(text), ensure_ascii=False, separators=(",", ":"))
        yield line.replace("\x85", "\\u0085").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029") + "\n"


def transcript(folder: Path, sid: str) -> Path | None:
    """Expose SQLite events as a private JSONL snapshot for existing readers and archives."""
    if not sid:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]+", sid):
        raise ValueError("Invalid OpenClaw session ID")
    with _store(folder) as (db, tables):
        if "transcript_events" not in tables:
            return folder / f"{sid}.jsonl"
        data = "".join(_events(db, sid)).encode()
    if not data:
        return None
    directory = folder.parent / SNAPSHOT_DIR
    if directory.is_symlink():
        raise ValueError("Unsafe OpenClaw snapshot directory")
    directory.mkdir(mode=0o700, exist_ok=True)
    target = directory / f"{sid}.jsonl"
    if not target.is_symlink() and target.is_file() and target.read_bytes() == data:
        return target
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        tmp.write(data)
    try:
        os.replace(tmp.name, target)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return target
