from memory_bench_platform import cli
from memory_bench_platform.trace_runtime.bundle import BundleWriter
from memory_bench_platform.trace_runtime.protocol import TraceScope
from test_trace_identity import record, changed


def test_cli_replay_restores_marked_ids(tmp_path):
    r = record()
    path = tmp_path / "bundle"
    writer = BundleWriter(path, bundle_id="b", profile_id="openai-compatible@1",
        channels={"llm": dict(protocol=r.protocol, match_mode="strict", order_scope="fingerprint")})
    writer.append(r)
    writer.finalize()
    args = cli.build_parser().parse_args(["run", "--trace-copies", "2", "--benchmark", "locomo", "--agent", "openclaw",
        "--trace-mode", "replay-zero-delay", "--trace-bundle", str(path), "--trace-identity-policy", "llm=ogmemory-ids/1"])
    m = cli.TraceRuntime.prepare(cli.build_trace_runtime_config(args, {}))._matchers["llm"]
    request = changed(r, "fact 42")
    got = m.match(request, TraceScope())
    assert got.response.body_bytes() == b'{"id":"msg_bbbbbbbbbbbb"}'
    assert r.response.body == {"id": "msg_aaaaaaaaaaaa"}
    msg = request.body["messages"][0]
    msg["content"] = msg["content"].replace("b" * 24, "c" * 24)
    assert m.match(request, TraceScope()) is None
    assert m.snapshot().matched == 1 and m.snapshot().remaining == 1
