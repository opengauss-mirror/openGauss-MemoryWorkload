"""Load published Cordis packages and observe their HTTP calls for one Harness turn."""
import hashlib
import json
import os
import secrets
import threading
from contextlib import contextmanager
from importlib import import_module
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import requests

runtime = import_module("skills.agents.deepseek-harness.scripts.harness_runtime")
ConfigurationError = runtime.ConfigurationError


def _plugin_digest(directory):
    """Hash the packaged manifest and JavaScript, independent of tar timestamps and Git EOLs."""
    digest = hashlib.sha256()
    files = [directory / "package.json", directory / "index.js", *(directory / "lib").rglob("*.js")]
    for path in sorted(files):
        contents = path.read_bytes().replace(b"\r\n", b"\n")
        digest.update(path.relative_to(directory).as_posix().encode() + b"\0" + hashlib.sha256(contents).digest())
    return digest.hexdigest()


def settings(plugin):
    package = plugin.runtime["package"]
    if os.getenv("DSH_ALLOW_DEV_PLUGIN") != "true":
        raise ConfigurationError("Experimental oGMemory build requires DSH_ALLOW_DEV_PLUGIN=true")
    modules = os.getenv("DSH_PLUGIN_NODE_MODULES")
    if not modules:
        raise ConfigurationError("Set DSH_PLUGIN_NODE_MODULES to the installed node_modules directory")
    directory = (Path(modules) / package["name"]).resolve()
    if not (directory / "package.json").is_file():
        raise ConfigurationError(f"Missing official package {package['name']}")
    installed = json.loads((directory / "package.json").read_text(encoding="utf-8"))
    if any(installed.get(k) != package[k] for k in ("name", "version")):
        raise ConfigurationError(f"Expected {package['name']}@{package['version']}")
    entry = (directory / installed["main"]).resolve()
    if not entry.is_relative_to(directory) or not entry.is_file():
        raise ConfigurationError("Missing native plugin entry")
    if _plugin_digest(directory) != package["sha256"]:
        raise ConfigurationError(f"Installed plugin does not match source commit {package['source_commit']}")
    if plugin.memory != "ogmemory":
        raise ConfigurationError("Unsupported native memory service")
    url = os.getenv("OGMEM_API_URL", "")
    key = os.getenv("OGMEM_API_KEY", "")
    parsed = urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username
            or parsed.query or parsed.fragment):
        raise ConfigurationError("Invalid native memory service URL")
    if (parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1")
            and os.getenv("DSH_ALLOW_INSECURE_HTTP") != "true"):
        raise ConfigurationError("Use HTTPS or explicitly enable DSH_ALLOW_INSECURE_HTTP")
    return entry, url.rstrip("/"), key


def _verified_response(data, *, ingest):
    if not isinstance(data, dict) or data.get("error"):
        return False
    if "ok" in data and data["ok"] is not True:
        return False
    failures = ("failed", "error", "degraded", "needs_confirmation")
    if any(str(data.get(field, "")).strip().lower() in failures for field in ("status", "request_status")):
        return False
    if ingest:
        return data.get("ok") is True and data.get("accepted", True) is True
    # Compose can return an empty message list or the plugin's text slots without an ok flag.
    if "messages" in data:
        return isinstance(data["messages"], list)
    slots = ("identityContext", "episodicContext", "sessionContext", "taskContext", "retrievedEvidence")
    return any(isinstance(data.get(slot), str) for slot in slots)


@contextmanager
def native_turn(request, root, plugin):
    meta = request.get("metadata", {})
    entry, upstream, key = settings(plugin)
    scope = meta.get("scope_id")
    if not scope or not request.get("task_id") or meta.get("purpose") not in ("memory_ingest", "memory_qa"):
        raise ConfigurationError("Invalid Harness task, scope or phase")
    ingest = meta["purpose"] == "memory_ingest"
    user = "mbp-" + hashlib.sha256(scope.encode()).hexdigest()[:24]
    token = secrets.token_hex(24)
    expected = "/api/v1/after_turn" if ingest else "/api/v1/compose"
    receipt = dict(scope_id=scope, task=request["task_id"], package=plugin.runtime["package"],
                   action="ingest" if ingest else "recall", status="unverified", calls=[])
    started = threading.Event()
    finished = threading.Event()

    def await_capture(_events):
        if started.wait(10):
            finished.wait(310)

    class Observer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.headers.get("X-API-Key") != token:
                self.send_error(403)
                return
            dispose = ingest and self.path == "/api/v1/dispose"
            if self.command != "POST" or (self.path != expected and not dispose):
                receipt.update(status="violation", reason="Unexpected oGMemory request for this phase")
                self.send_error(403)
                return
            if self.path == expected:
                started.set()
            headers = {"Content-Type": "application/json"}
            if key:
                headers["X-API-Key"] = key
            for name in ("X-Account-ID", "X-User-ID", "X-Agent-ID"):
                if name in self.headers:
                    headers[name] = self.headers[name]
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            call = {"path": self.path}
            receipt["calls"].append(call)
            try:
                payload = json.loads(body)
                if payload.get("accountId") != user or payload.get("userId") != user:
                    receipt.update(status="violation", reason="oGMemory request identity mismatch")
                    self.send_error(403)
                    return
                response = requests.request(self.command, upstream + self.path, data=body,
                                            headers=headers, timeout=300, allow_redirects=False)
                call["http_status"] = response.status_code
                self.send_response(response.status_code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(response.content)
                if self.path == expected and 200 <= response.status_code < 300:
                    if _verified_response(response.json(), ingest=ingest) and receipt["status"] != "violation":
                        receipt["status"] = "verified"
            except (requests.RequestException, ValueError, OSError, AttributeError) as exc:
                call["error"] = type(exc).__name__
                if "http_status" not in call:
                    self.send_error(502)
            finally:
                if self.path == expected:
                    finished.set()

        do_POST = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Observer) as server:
        local = f"http://127.0.0.1:{server.server_port}"
        config = dict(userId=user, autoCapture=ingest, autoRecall=not ingest)
        config.update(baseUrl=local, accountId=user, agentId="deepseek-harness",
                      apiKeyEnv="OGMEM_DSH_API_KEY", toolsEnabled=False, traceEnabled=False,
                      pendingDir=str(root / "pending"), shutdownTimeoutMs=310000)
        env = {"OGMEM_DSH_API_KEY": token, "OGMEM_AUTO_CAPTURE": str(ingest),
               "OGMEM_AUTO_RECALL": str(not ingest)}
        patch = root / "native.patch.yml"
        patch.write_text(json.dumps([{"insert": [{"id": "native-memory", "name": str(entry),
                                                   "config": config}]}]), encoding="utf-8")
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield runtime.Turn(
                patches=(str(patch),), env=env, receipt=receipt,
                on_completed=await_capture if ingest else None,
                sdk_options={"shutdown_timeout_seconds": 315 if ingest else 1},
            )
        finally:
            server.shutdown()
            worker.join()
        if receipt["status"] == "unverified":
            receipt["reason"] = "No successful native memory request observed"
