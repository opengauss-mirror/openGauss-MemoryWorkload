"""Exercise official Cordis plugins against local HTTP fixtures with the optional SDK."""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from memory_bench_platform.integration import run_agent_task
from memory_bench_platform.protocol import RenderedTaskInput


@pytest.fixture
def endpoints():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, body))
            self.send_response(200)
            if self.path != "/v1/messages":
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "ok": True, "retrievedEvidence": "evidence-ogmemory",
                }).encode())
                return
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": "OK"}
            events = [
                ("message_start", {"message": {
                    "id": "msg_1", "type": "message", "role": "assistant", "content": [],
                    "model": body["model"], "stop_reason": None, "stop_sequence": None,
                    "usage": {"input_tokens": 33, "output_tokens": 0}}}),
                ("content_block_start", {"index": 0, "content_block": block}),
                ("content_block_delta", {"index": 0, "delta": delta}),
                ("content_block_stop", {"index": 0}),
                ("message_delta", {"delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                   "usage": {"output_tokens": 2}}),
                ("message_stop", {}),
            ]
            for name, data in events:
                payload = json.dumps({"type": name, **data})
                self.wfile.write(f"event: {name}\ndata: {payload}\n\n".encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux SDK runtime test")
def test_harness_capture_and_read_only_recall(endpoints):
    pytest.importorskip("deepseek_harness")
    if not os.getenv("DSH_PLUGIN_NODE_MODULES"):
        pytest.skip("Install the official Harness plugins to run the SDK integration test")
    url, calls = endpoints
    env = {"DEEPSEEK_BASE_URL": url + "/v1", "DEEPSEEK_API_KEY": "test", "NO_PROXY": "127.0.0.1",
           "DSH_ALLOW_DEV_PLUGIN": "true", "OGMEM_API_URL": url, "OGMEM_API_KEY": "test"}
    for phase, text in [("ingest", "Original history"), ("qa", "Question: What happened?")]:
        request = RenderedTaskInput(
            task_id=phase, messages=[{"role": "user", "content": text}],
            metadata={"memory_integration": "agent_plugin", "memory_plugin_id": "deepseek-harness-ogmemory",
                      "scope_id": "run:one", "purpose": f"memory_{phase}"},
        )
        response = run_agent_task("deepseek-harness", request, environment=env, timeout_seconds=60)
        assert response["status"] == "ok", response
        assert response["raw"]["memory_receipt"]["task"] == phase
        assert response["raw"]["memory_receipt"]["status"] == "verified"

    assert "evidence-" not in json.dumps(calls[0][1]["messages"])
    assert "evidence-ogmemory" in json.dumps(calls[-1][1]["messages"])
    paths = [path for path, _ in calls]
    assert paths.count("/api/v1/after_turn") == 1
    write = calls[paths.index("/api/v1/after_turn")][1]
    read = calls[paths.index("/api/v1/compose")][1]
    assert write["wait"] and write["accountId"] == read["accountId"]
    assert "/api/v1/compact" not in paths
    assert not calls[-1][1].get("tools")
