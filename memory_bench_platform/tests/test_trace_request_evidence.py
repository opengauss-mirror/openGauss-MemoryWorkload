import base64
from decimal import Decimal
import json

import pytest

from memory_bench_platform import cli
from memory_bench_platform.trace_runtime import protocol as trace_protocol
from memory_bench_platform.trace_runtime.bundle import BundleWriter
from memory_bench_platform.trace_runtime.matching import ReplayMatcher
from memory_bench_platform.trace_runtime.protocol import CURRENT_KEY_VERSION, TraceMatching
from test_trace_capture_replay import capture_one
from test_trace_identity import changed, record


def test_cli_replay_restores_marked_ids(tmp_path):
    raw = json.dumps(record().request.body).replace("0.7", "1e400").encode()
    r = capture_one(tmp_path, "openai-chat-completions", "/v1/chat/completions", raw)
    assert r.matching.key_version == f"{r.protocol}/{CURRENT_KEY_VERSION}" and str(r.request.body["temperature"]) == "1E+400"
    r.response.raw_body_base64, r.response.body["score"], r.matching.metadata_message = None, Decimal("0.12345678901234567891"), 0
    path = tmp_path / "reviewed"
    writer = BundleWriter(path, bundle_id="b", profile_id="openai-compatible@1",
                          channels={"model": dict(protocol=r.protocol, match_mode="strict", order_scope="fingerprint")})
    plain = capture_one(tmp_path / "plain", r.protocol, r.request.path + "?route=plain", raw.replace(b"a" * 12, b"d" * 12))
    writer.append(r)
    writer.append(plain)
    writer.finalize()
    args = cli.build_parser().parse_args([
        "run", "--trace-copies", "2", "--benchmark", "locomo", "--agent", "openclaw",
        "--trace-mode", "replay-zero-delay", "--trace-bundle", str(path), "--trace-identity-policy", "model=ogmemory-ids/1",
    ])
    m = cli.TraceRuntime.prepare(cli.build_trace_runtime_config(args, {}))._matchers["model"]
    req = changed(r, "fact 42")
    req.headers["content-type"] = "application/problem+json"
    assert m.match(req, r.scope) is None
    req.headers["content-type"] = "Application/JSON; charset=utf-8"
    req.headers.pop("content-encoding")
    assert m.match(req, r.scope) is None
    req.headers["content-encoding"] = " GZip "
    assert m.match(req.model_copy(update={"path": plain.request.path}), r.scope) is None
    assert m.match(req, r.scope).response.body_bytes() == b'{"id":"msg_bbbbbbbbbbbb","score":0.12345678901234567891}'
    assert r.response.body["id"] == "msg_aaaaaaaaaaaa"
    req.body["messages"][0]["content"] = req.body["messages"][0]["content"].replace("b" * 24, "c" * 24)
    assert m.match(req, r.scope) is None and m.match(plain.request, plain.scope) is not None
    assert m.snapshot().matched == 2 and m.snapshot().remaining == 2


@pytest.mark.parametrize("mode", ["strict", "fingerprint", "ordered"])
def test_legacy_body_evidence(mode):
    r = record()
    r.matching.metadata_message, r.matching.mode, r.request.body = None, mode, "hello"

    def load(*records):
        return ReplayMatcher(records=records or [r], match_mode=mode, copies=1)

    for headers in ({"content-type": "application/json"}, {"content-type": "text/plain; profile=JSON"}):
        r.request.headers = headers
        with pytest.raises(ValueError, match="evidence_missing"):
            load()
    r.request.headers["content-length"] = "5"
    quoted = r.model_copy(deep=True)
    quoted.request.headers["content-length"] = "7"
    m = load(r, quoted)
    assert m.recorded_json_parsing(r.request) and m.match(quoted.request, r.scope) is quoted
    assert m.match(r.request.model_copy(update={"body": None, "raw_body_base64": base64.b64encode(b"hello").decode()}), r.scope) is r
    emoji = r.model_copy(deep=True)
    emoji.request.body, emoji.request.headers = "😀😀😀", {"content-type": "text/plain; profile=JSON", "Content-Length": "12"}
    assert load(emoji).match(emoji.request.model_copy(update={"body": None, "raw_body_base64": base64.b64encode("😀😀😀".encode()).decode()}), r.scope) is emoji
    emoji.request.headers["Content-Length"] = "10"
    with pytest.raises(ValueError, match="re-record"):
        load(emoji)
    r.request.body = None
    rejected = [{"content-type": "application/json", "content-encoding": "gzip"}, {"Transfer-Encoding": "chunked"},
                {"Content-Length": "4"}, {"Content-Length": "bad"}, *([{"content-type": "application/json"}] if mode != "ordered" else [])]
    for headers in rejected:
        r.request.headers = headers
        with pytest.raises(ValueError, match="re-record"):
            load()
    for headers in ({}, {"Content-Length": " 0 "}):
        r.request.headers = headers
        assert load().match(r.request, r.scope) is r
    r.request.headers, r.request.body = {"content-type": "application/x-ndjson", "Content-Length": "999"}, '{}\n{"i":2}\n'
    with pytest.raises(ValueError, match="re-record"):
        load()
    raw = r.request.body.encode()
    r.request.headers["Content-Length"] = f" {len(raw)} "
    assert load().match(r.request.model_copy(update={"body": None, "raw_body_base64": base64.b64encode(raw).decode()}), r.scope) is r


@pytest.mark.parametrize("legacy_version", ["1", None])
def test_ordered_precision_is_scoped_to_legacy_records(legacy_version, monkeypatch):
    old, value = record(), Decimal("0.12345678901234567891")
    old.request.body = {"data": [float(value)]}
    old.matching = TraceMatching(mode="ordered", key_version=f"{old.protocol}/{legacy_version}", key="legacy") if legacy_version else None
    new = old.model_copy(deep=True)
    new.matching = TraceMatching(mode="ordered", key_version=f"{old.protocol}/2", key="current")
    monkeypatch.setattr(trace_protocol, "CURRENT_KEY_VERSION", "3")
    assert new.evidence_rules.precise_body
    actual = old.request.model_copy(update={"body": {"data": [value]}})
    assert ReplayMatcher(records=[old], match_mode="ordered", copies=1).match(actual, old.scope) is old
    assert ReplayMatcher(records=[new], match_mode="ordered", copies=1).match(actual, new.scope) is None
    new.request = actual
    with pytest.raises(ValueError, match="ambiguous ordered fingerprints"):
        ReplayMatcher(records=[old, new], match_mode="ordered", copies=1)
