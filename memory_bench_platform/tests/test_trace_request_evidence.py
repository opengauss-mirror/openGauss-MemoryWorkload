import base64
from decimal import Decimal
import json
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.error import HTTPError

import pytest

from memory_bench_platform import cli
from memory_bench_platform.protocol import TraceChannelConfig, TraceRuntimeConfig
from memory_bench_platform.trace_runtime import TraceRuntime
from memory_bench_platform.trace_runtime.redaction import redact_json
from memory_bench_platform.trace_runtime import protocol as trace_protocol
from memory_bench_platform.trace_runtime.bundle import BundleWriter
from memory_bench_platform.trace_runtime.matching import ReplayMatcher, identity_key, matching_key
from memory_bench_platform.trace_runtime.protocol import CURRENT_KEY_VERSION, TraceMatching, TraceScope
from test_trace_capture_replay import capture_one, _ProviderHandler, _post
from test_trace_identity import changed, record
from test_trace_matching import _embedding_record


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


def test_legacy_lossy_requests_are_not_usable_as_strict_evidence():
    record = _embedding_record(1)
    record.request.body["input"] = ["https://example.test/?token=[REDACTED]"]
    with pytest.raises(ValueError, match="trace_request_evidence_missing"):
        ReplayMatcher(records=[record], match_mode="strict", copies=1)


def message_record():
    r = record()
    r.matching = None
    r.request.body["messages"] = [{"role": "user", "id": "msg_aaaaaaaaaaaa", "content": "fact 42"}]
    return r


def current_proof(source, raw, pointers=(), mode="strict"):
    return TraceMatching(
        mode=mode, key="stored", key_version=f"{source.protocol}/{CURRENT_KEY_VERSION}",
        request_key=matching_key(raw, "strict", source.scope),
        identity_key=identity_key(raw), redact_json_pointers=pointers,
        fingerprint_key=matching_key(raw, "fingerprint", source.scope) if mode == "fingerprint" else None,
    )


@pytest.mark.parametrize("pointers", [(), ("/temperature",)])
def test_exact_evidence_keeps_identity_remapping_and_business_values_separate(pointers):
    source = message_record()
    source.request.body["messages"].append({"role": "user", "content": "https://example.test/?token=alpha"})
    raw = source.request.model_copy(deep=True)
    source.matching = current_proof(source, raw, pointers)
    source.request.body = redact_json(raw.body, pointers)
    matcher = ReplayMatcher(records=[source], match_mode="strict", copies=1, identity_policy="ogmemory-ids/1")
    current = changed(source.model_copy(update={"request": raw}), "fact 42")
    wrong = current.model_copy(deep=True)
    wrong.body["messages"][-1]["content"] = "https://example.test/?token=beta"
    assert matcher.match(wrong, TraceScope()) is None
    assert json.loads(matcher.match(current, TraceScope()).response.body_bytes()) == {"id": "msg_" + "b" * 12}
    assert matcher.snapshot().remaining == 0


@pytest.mark.parametrize("protocol,identity", [("openai-embeddings", None), ("openai-chat-completions", "ogmemory-ids/1")])
def test_raw_request_evidence_distinguishes_unparsed_bodies(protocol, identity):
    record = _embedding_record(1)
    record.protocol = protocol
    original = record.request.model_copy(update={"body": None, "raw_body_base64": "YWxwaGE="})
    record.request = original.model_copy(update={"raw_body_base64": None})
    record.matching = current_proof(record, original)
    matcher = ReplayMatcher(records=[record], match_mode="strict", copies=1, identity_policy=identity)
    assert matcher.match(original.model_copy(update={"raw_body_base64": "YmV0YQ=="}), TraceScope()) is None
    assert matcher.match(original.model_copy(update={"raw_body_base64": None}), TraceScope()) is None
    assert matcher.match(original, TraceScope()) is not None


def test_legacy_request_without_body_evidence_is_rejected():
    record = _embedding_record(1)
    record.request.body = None
    with pytest.raises(ValueError, match="trace_request_evidence_missing"):
        ReplayMatcher(records=[record], match_mode="strict", copies=1)


@pytest.mark.parametrize("reverse", [False, True])
def test_mixed_legacy_and_redacted_queue_heads_keep_fifo_and_identity_bindings(reverse):
    legacy = message_record()
    raw = legacy.request.model_copy(deep=True)
    recent = legacy.model_copy(deep=True)
    recent.trace_id = "recent"
    recent.request.body = redact_json(raw.body, ("/temperature",))
    recent.matching = current_proof(recent, raw, ("/temperature",))
    records = [recent, legacy] if reverse else [legacy, recent]
    matcher = ReplayMatcher(records=records, match_mode="strict", copies=2, identity_policy="ogmemory-ids/1")
    for expected in records:
        for _ in range(2):
            assert matcher.match(changed(legacy, "fact 42"), TraceScope()).trace_id == expected.trace_id
    assert matcher.snapshot().matched == 4 and matcher.snapshot().remaining == 0
    assert matcher.match(changed(legacy, "fact 42"), TraceScope()) is None
    assert matcher.snapshot().mismatched == 1


def test_fingerprint_evidence_keeps_stream_only_relaxation():
    record = _embedding_record(1)
    record.request.body["stream"] = False
    record.matching = current_proof(record, record.request, mode="fingerprint")
    matcher = ReplayMatcher(records=[record], match_mode="fingerprint", copies=1)
    current = record.request.model_copy(deep=True)
    current.body["stream"] = True
    assert matcher.match(current, TraceScope()) is not None


@pytest.mark.parametrize("mode,remap", [("strict", False), ("fingerprint", False), ("strict", True)])
def test_original_target_is_matched_but_never_archived(tmp_path, mode, remap):
    source = message_record()
    path = "/v1/chat/completions" if remap else "/v1/embeddings"
    payload = source.request.body if remap else {"model": "embed", "input": ["hello"]}
    payload["metadata"] = {"user_id": "private-metadata"}
    actual = changed(source, "fact 42").body if remap else payload
    key = "api_key" if mode == "fingerprint" else "token"
    target = path + f"?route=2&{key}=alpha"

    class Provider(_ProviderHandler):
        def do_POST(self):
            assert self.path == target
            self.path = path
            super().do_POST()

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        channel = TraceChannelConfig(protocol=source.protocol if remap else "openai-embeddings",
            match_mode=mode, order_scope="fingerprint", redact_json_pointers=["/metadata/user_id"],
            upstream_base_url=f"http://127.0.0.1:{server.server_port}")
        capture = TraceRuntime.prepare(TraceRuntimeConfig(mode="capture", profile_id="test",
            output_path=str(tmp_path / "bundle"), channels={"model": channel}))
        try:
            with capture.activate() as bindings:
                _post(bindings.endpoints["model"] + target, payload, request_id="source")
        finally:
            server.shutdown()
            thread.join(timeout=5)
    assert capture.verify_and_collect().valid
    replay = TraceRuntime.prepare(TraceRuntimeConfig(mode="replay-zero-delay", profile_id="test",
        bundle_path=str(tmp_path / "bundle"), channels={"model": channel.model_copy(update={
            "upstream_base_url": None, "redact_json_pointers": [], "identity_policy": "ogmemory-ids/1" if remap else None})}))
    with replay.activate() as bindings:
        url = bindings.endpoints["model"] + target
        with pytest.raises(HTTPError) as error:
            _post(url.replace("alpha", "beta"), actual, request_id="different")
        assert error.value.code == 409
        assert _post(url, actual, request_id="correct")[0] == 200
    summary = replay.verify_and_collect()
    assert not summary.valid and summary.channels["model"].matched == summary.channels["model"].mismatched == 1
    replay.collect(tmp_path, summary)
    for file in (tmp_path / "bundle/model/records.jsonl", tmp_path / "artifacts/trace_runtime/mismatch.jsonl"):
        text = file.read_text()
        assert "private-metadata" not in text
        assert "alpha" not in text and "beta" not in text and f"{key}=[REDACTED]" in text


@pytest.mark.parametrize("version", [None, "1", CURRENT_KEY_VERSION, "unknown"])
def test_redacted_target_without_original_evidence_cannot_be_replayed(version):
    record = _embedding_record(1)
    record.request.path += "?token=[REDACTED]"
    if version:
        record.matching = TraceMatching(mode="strict", key="stored", key_version=f"{record.protocol}/{version}")
    with pytest.raises(ValueError, match="trace_request_evidence_missing"):
        ReplayMatcher(records=[record], match_mode="strict", copies=1)


def test_ordered_replay_does_not_merge_masked_sessions():
    record = _embedding_record(1)
    record.scope.session_id = "[REDACTED]"
    with pytest.raises(ValueError, match="trace_order_scope_redacted"):
        ReplayMatcher(records=[record], match_mode="ordered", order_scope="session", copies=1)
