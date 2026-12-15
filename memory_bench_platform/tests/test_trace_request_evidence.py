import base64
import json
from decimal import Decimal
import pytest
from memory_bench_platform.trace_runtime.matching import ReplayMatcher
from memory_bench_platform.trace_runtime.protocol import TraceMatching
from memory_bench_platform import cli
from memory_bench_platform.trace_runtime.bundle import BundleWriter
from test_trace_identity import record, changed
from test_trace_capture_replay import capture_one

def test_cli_replay_restores_marked_ids(tmp_path):
    raw = json.dumps(record().request.body).replace("0.7", "1e400").encode()
    r = capture_one(tmp_path, "openai-chat-completions", "/v1/chat/completions", raw)
    assert r.matching.key_version.endswith("/8") and str(r.request.body["temperature"]) == "1E+400"
    r.response.raw_body_base64 = None
    r.response.body["score"] = Decimal("0.12345678901234567891")
    r.matching.metadata_message = 0
    path = tmp_path / "reviewed"
    writer = BundleWriter(path, bundle_id="b", profile_id="openai-compatible@1",
        channels={"model": dict(protocol=r.protocol, match_mode="strict", order_scope="fingerprint")})
    writer.append(r)
    plain = capture_one(tmp_path / "plain", r.protocol, r.request.path + "?route=plain", raw.replace(b"a"*12, b"d"*12))
    writer.append(plain)
    writer.finalize()
    args = cli.build_parser().parse_args(["run", "--trace-copies", "2", "--benchmark", "locomo", "--agent", "openclaw",
        "--trace-mode", "replay-zero-delay", "--trace-bundle", str(path), "--trace-identity-policy", "model=ogmemory-ids/1"])
    m = cli.TraceRuntime.prepare(cli.build_trace_runtime_config(args, {}))._matchers["model"]
    request = changed(r, "fact 42")
    request.headers["content-type"] = "application/problem+json"
    assert m.match(request, r.scope) is None
    request.headers["content-type"] = "Application/JSON; charset=utf-8"
    request.headers.pop("content-encoding")
    assert m.match(request, r.scope) is None
    request.headers["content-encoding"] = " GZip "
    assert m.match(request.model_copy(update={"path": plain.request.path}), r.scope) is None
    assert m.match(request, r.scope).response.body_bytes() == b'{"id":"msg_bbbbbbbbbbbb","score":0.12345678901234567891}'
    assert r.response.body["id"] == "msg_aaaaaaaaaaaa"
    msg = request.body["messages"][0]
    msg["content"] = msg["content"].replace("b" * 24, "c" * 24)
    assert m.match(request, r.scope) is None
    assert m.match(plain.request, plain.scope) is not None
    assert m.snapshot().matched == 2 and m.snapshot().remaining == 2

@pytest.mark.parametrize("mode", ["strict", "fingerprint", "ordered"])
def test_legacy_body_evidence(mode):
    r = record()
    r.matching.metadata_message, r.matching.mode = None, mode
    r.request.headers = {"content-type": "application/json"}
    r.request.body = "hello"
    with pytest.raises(ValueError, match="evidence_missing"):
        ReplayMatcher(records=[r], match_mode=mode, copies=1)
    r.request.headers = {"content-type": "text/plain; profile=JSON"}
    with pytest.raises(ValueError, match="evidence_missing"):
        ReplayMatcher(records=[r], match_mode=mode, copies=1)
    r.request.headers["content-length"] = "5"
    quoted = r.model_copy(deep=True)
    quoted.request.headers["content-length"] = "7"
    m = ReplayMatcher(records=[r, quoted], match_mode=mode, copies=1)
    assert m.recorded_json_parsing(r.request) and m.match(quoted.request, r.scope) is quoted
    text = r.request.model_copy(update={"body": None, "raw_body_base64": base64.b64encode(b"hello").decode()})
    assert m.match(text, r.scope) is r
    r.request.headers = {"content-type": "application/json"}
    r.request.headers["content-encoding"], r.request.body = "gzip", None
    with pytest.raises(ValueError, match="re-record"):
        ReplayMatcher(records=[r], match_mode=mode, copies=1)
    if mode == "ordered":
        for headers in ({"Transfer-Encoding": "chunked"}, {"Content-Length": "4"}):
            r.request.headers = headers
            with pytest.raises(ValueError, match="re-record"):
                ReplayMatcher(records=[r], match_mode=mode, copies=1)
        r.request.headers = {}
        assert ReplayMatcher(records=[r], match_mode=mode, copies=1).match(r.request, r.scope) is r
    r.request.headers, r.request.body = {"content-type": "application/x-ndjson"}, '{}\n{"i":2}\n'
    live = r.request.model_copy(update={"body": None, "raw_body_base64": base64.b64encode(r.request.body.encode()).decode()})
    assert ReplayMatcher(records=[r], match_mode=mode, copies=1).match(live, r.scope) is r


@pytest.mark.parametrize("version", [1, 4])
def test_ordered_precision_is_scoped_to_legacy_records(version):
    old = record()
    value = Decimal("0.12345678901234567891")
    old.request.body = {"data": [float(value)]}
    old.matching = TraceMatching(mode="ordered", key_version=f"{old.protocol}/{version}", key="legacy")
    new = old.model_copy(deep=True)
    new.matching.key_version = f"{old.protocol}/5"
    actual = old.request.model_copy(update={"body": {"data": [value]}})
    assert ReplayMatcher(records=[old], match_mode="ordered", copies=1).match(actual, old.scope) is old
    assert ReplayMatcher(records=[new], match_mode="ordered", copies=1).match(actual, new.scope) is None
    new.request = actual
    with pytest.raises(ValueError, match="ambiguous ordered fingerprints"):
        ReplayMatcher(records=[old, new], match_mode="ordered", copies=1)
