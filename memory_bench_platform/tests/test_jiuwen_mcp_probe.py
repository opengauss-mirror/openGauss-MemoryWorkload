"""Exercise the shipped Gateway probe against real JSON/SSE HTTP responses."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node needed for shipped Gateway probe")


@pytest.mark.parametrize("stream,valid", [(True, True), (False, True), (False, False)])
def test_probe_accepts_matching_initialize_without_waiting_for_sse_eof(stream, valid):
    release = threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            payload = json.dumps({"jsonrpc": "2.0", "id": 1 if valid else 2,
                                  "result": {"protocolVersion": "2025-03-26"}})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            if not stream:
                self.send_header("Content-Length", str(len(payload.encode())))
            self.end_headers()
            if stream:
                for chunk in ["event: message\r\ndata: ", payload[:20], payload[20:]+"\r\n\r\n"]:
                    self.wfile.write(chunk.encode())
                    self.wfile.flush()
                release.wait(10)  # leave stream open after sending initialize
            else:
                self.wfile.write(payload.encode())
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    root = Path(__file__).resolve().parents[2]
    cfg = yaml.safe_load((root/"examples/jiuwenmemory-openclaw/deployment.yaml").read_text())
    script = cfg["agents"]["claw"]["verify"]["command"][-1]
    # Exercise the shipped probe without requiring a local OpenClaw installation.
    script = """
        require('node:child_process').execFileSync = (file, args) => {
            if (file !== 'openclaw' || JSON.stringify(args) !== '["--version"]')
                throw Error('unexpected command');
            return 'OpenClaw 2026.6.9';
        };
    """ + script
    try:
        env = {**os.environ, "MEMORY_URL": f"http://127.0.0.1:{server.server_port}"}
        result = subprocess.run([NODE, "-e", script], env=env, text=True,
                                capture_output=True, timeout=8)
        assert (result.returncode == 0) is valid, result.stderr
        if valid:
            report = json.loads(result.stdout)
            assert report["reachable"]["memory"] is True
            assert report["version"] == "OpenClaw 2026.6.9"
        assert not release.is_set()
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join()
