import json
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.error import HTTPError

import pytest

from test_trace_capture_replay import _ProviderHandler, _post
from memory_bench_platform.protocol import TraceChannelConfig, TraceRuntimeConfig
from memory_bench_platform.trace_runtime import TraceRuntime


@pytest.mark.parametrize("mode", ["strict", "fingerprint"])
@pytest.mark.parametrize("protocol,path,payload,changed", [
    ("openai-embeddings", "/v1/embeddings", {"model": "embed", "input": ["https://example.test/?token=alpha"]},
     {"model": "embed", "input": ["https://example.test/?token=beta"]}),
    ("openai-chat-completions", "/v1/chat/completions",
     {"model": "chat", "messages": [{"role": "user", "content": "https://example.test/?token=alpha"}]},
     {"model": "chat", "messages": [{"role": "user", "content": "https://example.test/?token=beta"}]}),
])
def test_lossy_capture_still_requires_the_original_business_input(tmp_path, protocol, path, payload, changed, mode):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProviderHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    channel = TraceChannelConfig(protocol=protocol, match_mode=mode, order_scope="fingerprint",
                                 upstream_base_url=f"http://127.0.0.1:{server.server_address[1]}")
    capture = TraceRuntime.prepare(TraceRuntimeConfig(mode="capture", profile_id="test", output_path=str(tmp_path / "bundle"),
                                                     channels={"model": channel}))
    try:
        with capture.activate() as bindings:
            _post(bindings.endpoints["model"] + path, payload, request_id="source")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert capture.verify_and_collect().valid
    text = (tmp_path / "bundle/model/records.jsonl").read_text()
    assert "alpha" not in text and "[REDACTED]" in text
    replay = TraceRuntime.prepare(TraceRuntimeConfig(mode="replay-zero-delay", profile_id="test", bundle_path=str(tmp_path / "bundle"),
        channels={"model": channel.model_copy(update={"upstream_base_url": None})}))
    with replay.activate() as bindings:
        with pytest.raises(HTTPError) as error:
            _post(bindings.endpoints["model"] + path, changed, request_id="different")
        assert error.value.code == 409
        _post(bindings.endpoints["model"] + path, payload, request_id="correct")
    summary = replay.verify_and_collect()
    assert summary.channels["model"].matched == 1 and summary.channels["model"].mismatched == 1
    assert not summary.valid
