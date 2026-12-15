from memory_bench_platform import cli
from memory_bench_platform.trace_runtime.bundle import BundleWriter
from test_trace_identity import record, changed
from test_trace_capture_replay import capture_one


def test_cli_replay_restores_marked_ids(tmp_path):
    source = record()
    r = capture_one(tmp_path, source.protocol, source.request.path, source.request.body)
    assert r.matching.key_version.endswith("/3")
    r.matching.metadata_message = 0
    path = tmp_path / "reviewed"
    writer = BundleWriter(path, bundle_id="b", profile_id="openai-compatible@1",
        channels={"model": dict(protocol=r.protocol, match_mode="strict", order_scope="fingerprint")})
    writer.append(r)
    writer.finalize()
    args = cli.build_parser().parse_args(["run", "--trace-copies", "2", "--benchmark", "locomo", "--agent", "openclaw",
        "--trace-mode", "replay-zero-delay", "--trace-bundle", str(path), "--trace-identity-policy", "model=ogmemory-ids/1"])
    m = cli.TraceRuntime.prepare(cli.build_trace_runtime_config(args, {}))._matchers["model"]
    request = changed(r, "fact 42")
    assert b'"id":"msg_bbbbbbbbbbbb"' in m.match(request, r.scope).response.body_bytes()
    assert r.response.body["id"] == "msg_aaaaaaaaaaaa"
    msg = request.body["messages"][0]
    msg["content"] = msg["content"].replace("b" * 24, "c" * 24)
    assert m.match(request, r.scope) is None
    assert m.snapshot().matched == 1 and m.snapshot().remaining == 1
