import json
from decimal import Decimal
from memory_bench_platform import cli
from memory_bench_platform.trace_runtime.bundle import BundleWriter
from test_trace_identity import record, changed
from test_trace_capture_replay import capture_one

def test_cli_replay_restores_marked_ids(tmp_path):
    raw = json.dumps(record().request.body).replace("0.7", "1e400").encode()
    r = capture_one(tmp_path, "openai-chat-completions", "/v1/chat/completions", raw)
    assert r.matching.key_version.endswith("/4") and str(r.request.body["temperature"]) == "1E+400"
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
    assert m.match(request.model_copy(update={"path": plain.request.path}), r.scope) is None
    assert m.match(request, r.scope).response.body_bytes() == b'{"id":"msg_bbbbbbbbbbbb","score":0.12345678901234567891}'
    assert r.response.body["id"] == "msg_aaaaaaaaaaaa"
    msg = request.body["messages"][0]
    msg["content"] = msg["content"].replace("b" * 24, "c" * 24)
    assert m.match(request, r.scope) is None
    assert m.match(plain.request, plain.scope) is not None
    assert m.snapshot().matched == 2 and m.snapshot().remaining == 2
