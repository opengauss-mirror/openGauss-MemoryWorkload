from __future__ import annotations

import base64
import gzip
import http.client
import json
import socket
import zlib
from dataclasses import dataclass
from typing import Callable
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from memory_bench_platform.protocol import TraceChannelConfig, TraceCounterSnapshot, TraceRuntimeConfig, TraceRuntimeSummary
from memory_bench_platform.trace_runtime import TraceRuntime
from memory_bench_platform.trace_runtime.bundle import load_bundle
from memory_bench_platform.trace_runtime.matching import matching_key
from memory_bench_platform.trace_runtime.platform import trace_verification
from memory_bench_platform.trace_runtime.protocol import ProviderRequest, TraceScope


class _ProviderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        size = int(self.headers.get("content-length", "0"))
        request_body = self.rfile.read(size)
        payload = json.loads(request_body)
        if self.path == "/v1/chat/completions":
            response = {
                "id": "chat-1",
                "choices": [{"message": {"content": "captured"}}],
                "access_token": "response-token-must-not-be-recorded",
            }
        else:
            response = {
                "object": "list",
                "data": [
                    {"index": index, "embedding": [float(len(text)), 1.0]}
                    for index, text in enumerate(payload["input"])
                ],
            }
        response_body = json.dumps(response, separators=(",", ":")).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(response_body)))
        self.end_headers()
        self.wfile.write(response_body)

    def log_message(self, format, *args):
        return


class _GzipProviderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        size = int(self.headers.get("content-length", "0"))
        self.rfile.read(size)
        raw = json.dumps(
            {
                "output": [{"type": "message", "content": "captured"}],
                "access_token": "gzip-response-token-must-not-be-recorded",
            },
            separators=(",", ":"),
        ).encode()
        response_body = gzip.compress(raw[:20]) + gzip.compress(raw[20:])
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-encoding", "gzip")
        self.send_header("content-length", str(len(response_body)))
        self.end_headers()
        self.wfile.write(response_body)

    def log_message(self, format, *args):
        return


def _post(url: str, payload: dict, *, request_id: str) -> tuple[int, bytes]:
    body = json.dumps(payload, separators=(",", ":")).encode()
    request = Request(
        url,
        data=body,
        method="POST",
        headers={
            "content-type": "application/json",
            "authorization": "Bearer must-not-be-recorded",
            "x-request-id": request_id,
            "x-trace-session-id": "session-1",
        },
    )
    with urlopen(request, timeout=5) as response:
        return response.status, response.read()


def _mock_capture(tmp_path: Path, name: str, channel: TraceChannelConfig, send_fn, *, response_headers=None, response_body=b"ok", response_bodies=None):
    runtime = TraceRuntime.prepare(TraceRuntimeConfig(mode="capture", profile_id="test", output_path=str(tmp_path / "bundle"), channels={name: channel}))
    with runtime.activate() as bindings, patch("memory_bench_platform.trace_runtime.runtime.urlopen") as upstream:
        resp = upstream.return_value.__enter__.return_value
        resp.status, resp.headers = 200, dict(response_headers or {})
        if response_bodies is not None:
            resp.read.side_effect = list(response_bodies)
        else:
            resp.read.return_value = response_body
        send_fn(bindings.endpoints[name], upstream)
    return runtime


def capture_one(tmp_path, protocol, path, payload, mode="strict"):
    channel = TraceChannelConfig(protocol=protocol, match_mode=mode, order_scope="fingerprint", upstream_base_url="http://localhost")
    compressed = gzip.compress(payload[:1]) + gzip.compress(payload[1:]) + gzip.compress(b" ") * 256
    runtime = _mock_capture(
        tmp_path, "model", channel,
        lambda ep, _: urlopen(Request(ep + path, compressed, {"Content-Type": "application/json", "Content-Encoding": "gzip"}), timeout=5).read(),
        response_headers={"content-type": "application/json"}, response_body=b'{"id":"msg_aaaaaaaaaaaa"}',
    )
    assert runtime.verify_and_collect().valid
    with patch.object(Path, "read_bytes", side_effect=AssertionError("load_bundle must stream records")):
        return load_bundle(tmp_path / "bundle").records["model"][0]


@pytest.mark.parametrize("mode", ["strict", "fingerprint"])
@pytest.mark.parametrize("protocol,path,data", [
    ("openai-embeddings", "/v1/embeddings", {"input": ["https://example.test/?token=alpha"]}),
    ("openai-chat-completions", "/v1/chat/completions", {"messages": [{"role": "user", "content": "https://example.test/?token=alpha"}]}),
    ("openai-chat-completions", "/v1/chat/completions", "hello"),
    ("openai-chat-completions", "/v1/chat/completions", None),
])
def test_lossy_capture_still_requires_the_original_business_input(tmp_path, protocol, path, data, mode):
    payload = json.dumps(data).encode()
    invalid = [(raw, 400, {}) for raw in (b"hello", b"NaN", b"")]
    if isinstance(data, dict):
        payload = b'{"n":0.12345678901234567891,' + payload[1:]
        invalid += [(payload.replace(b"alpha", b"beta"), 409, {}), (payload.replace(b"891", b"892"), 409, {}),
                    (b'{"n":0,' + payload[1:], 400, {}), (b'{"nested":{"x":1,"x":2},' + payload[1:], 400, {})]
    elif isinstance(data, str):
        with pytest.raises(HTTPError, match="HTTP Error 400"):
            capture_one(tmp_path / "invalid", protocol, path, b"hello", mode)
    capture_one(tmp_path, protocol, path, payload, mode)
    text = (tmp_path / "bundle/model/records.jsonl").read_text()
    assert "alpha" not in text and (not isinstance(data, dict) or "[REDACTED]" in text)
    replay = TraceRuntime.prepare(TraceRuntimeConfig(mode="replay-zero-delay", profile_id="test", bundle_path=str(tmp_path / "bundle"), channels={}))
    with replay.activate() as bindings:
        url = bindings.endpoints["model"] + path
        invalid.append((payload.strip(b'"'), 409, {"Content-Type": "text/plain"}))
        compressed = gzip.compress(b" " + payload.replace(b"891", b"8910")) + gzip.compress(b"\n")
        invalid.extend((raw, 400, {"Content-Encoding": "gzip"}) for raw in (payload, compressed[:-1], compressed + b"x"))
        for changed, status, headers in invalid:
            if status == 409:
                changed, headers["Content-Encoding"] = gzip.compress(changed), "gzip"
            with pytest.raises(HTTPError, match=f"HTTP Error {status}"):
                urlopen(Request(url, changed, {"Content-Type": "application/json", **headers}), timeout=5)
        urlopen(Request(url, compressed, {"Content-Type": "application/json", "Content-Encoding": "gzip"}), timeout=5).read()
    summary = replay.verify_and_collect()
    assert not summary.valid and (snapshot := summary.channels["model"]).matched == 1 and snapshot.mismatched == sum(code == 409 for _, code, _ in invalid)
    assert snapshot.errors == sum(code == 400 for _, code, _ in invalid)


@pytest.mark.parametrize("scope", ["session", "user"])
@pytest.mark.parametrize("opaque", [False, True])
def test_unusable_order_scope_never_reaches_upstream(tmp_path, scope, opaque):
    field = scope + "_id"
    channel = TraceChannelConfig(protocol="memory-http", match_mode="ordered", order_scope=scope,
                                 upstream_base_url="http://localhost", redact_json_pointers=[] if opaque else ["/metadata/" + field])
    body = json.dumps({"metadata": {field: "private"}}).encode()
    headers = {"Content-Type": "application/json", **({"Content-Encoding": "deflate"} if opaque else {})}

    def send(ep, upstream):
        with pytest.raises(HTTPError) as error:
            urlopen(Request(ep + "/save", zlib.compress(body) if opaque else body, headers), timeout=5)
        assert error.value.code == 400 and json.load(error.value)["error"]["type"] == ("trace_order_scope_missing" if opaque else "trace_order_scope_redacted")
        upstream.assert_not_called()

    assert _mock_capture(tmp_path, "memory", channel, send).verify_and_collect().channels["memory"].errors == 1


@pytest.mark.parametrize("mode", ["ordered", "compat"])
@pytest.mark.parametrize("payload,encoding", [
    (b"", None), (b'{"input":[],"input":["x"]}', None), (b"null", None), (zlib.compress(b"null"), "deflate"),
])
def test_non_strict_capture_only_publishes_valid_evidence(tmp_path, mode, payload, encoding):
    channel = TraceChannelConfig(protocol="memory-http", match_mode=mode, order_scope="session", upstream_base_url="http://localhost")
    headers = {"Content-Type": "application/json", "X-Trace-Session-Id": "session-1", **({"Content-Encoding": encoding} if encoding else {})}

    def post_ok(ep, upstream=None):
        assert urlopen(Request(ep + "/save", payload, headers), timeout=5).read() == b"ok"
        assert upstream is None or (upstream.call_args.args[0].data == payload and upstream.call_args.args[0].get_header("Content-encoding") == encoding)

    assert _mock_capture(tmp_path, "memory", channel, post_ok).verify_and_collect().valid
    config = TraceRuntimeConfig(mode="replay-zero-delay", profile_id="test", bundle_path=str(tmp_path / "bundle"), channels={})
    for target in (None, "strict", "fingerprint"):
        config.channels = {} if target is None else {"memory": channel.model_copy(update={"match_mode": target})}
        if target is None or payload == b"null":
            rt = TraceRuntime.prepare(config)
            with rt.activate() as bindings:
                post_ok(bindings.endpoints["memory"])
            assert rt.verify_and_collect().valid
        else:
            with pytest.raises(ValueError, match="trace_request_evidence_missing"):
                TraceRuntime.prepare(config)


@dataclass(frozen=True)
class _BodyMatchCase:
    modes: tuple[str, ...]
    make_request: Callable[[int, str], tuple[bytes, dict[str, str]]]
    protocol: str = "memory-http"
    redact_pointers: tuple[str, ...] = ()
    replay_mode: str | None = None
    response_headers: tuple[tuple[str, str], ...] = ()
    make_response: Callable[[int, str], bytes] = lambda s, _m: str(s).encode()


def _deflate_json(body_fn: Callable[[int], bytes]) -> Callable[[int, str], tuple[bytes, dict[str, str]]]:
    return lambda s, _m: (zlib.compress(body_fn(s)), {"Content-Type": "application/json", "Content-Encoding": "deflate"})


_BODY_MATCH_CASES: dict[str, _BodyMatchCase] = {
    "embedding": _BodyMatchCase(("compat", "ordered"), _deflate_json(lambda s: json.dumps({"model": f"m{s}", "dimensions": s, "input": ["x"] * s}).encode()), protocol="openai-embeddings"),
    "decimal": _BodyMatchCase(("ordered",), _deflate_json(lambda s: b'{"n":0.1234567890123456789%d}' % s)),
    "string": _BodyMatchCase(("ordered",), _deflate_json(lambda s: b'"value%d"' % s)),
    "ndjson": _BodyMatchCase(
        ("strict", "fingerprint", "ordered"),
        lambda s, _m: (gzip.compress(b'{"password":"private"}\n{"size":%d}\n' % s), {"Content-Type": "application/x-ndjson", "Content-Encoding": "gzip"}),
        response_headers=(("content-type", "application/x-ndjson"),),
        make_response=lambda s, m: b'%d\n{"password":"%s"}\n' % (s, b"private" if m == "capture" else b"[REDACTED]"),
    ),
    "jsonl": _BodyMatchCase(("strict", "fingerprint", "ordered"), lambda s, _m: (b'{"password":"private"}' + (b"\n" if s == 1 else b"\r\n"), {"Content-Type": "application/x-ndjson"}), replay_mode="ordered"),
    "parameter": _BodyMatchCase(("strict", "fingerprint", "ordered"), lambda s, _m: (b'{"password":"private","note":"private-note"}' if s == 1 else b"plain", {"Content-Type": "text/plain; profile=JSON"}), redact_pointers=("/note",), replay_mode="ordered"),
    "parameter_json_string": _BodyMatchCase(("ordered",), lambda s, _m: (b'"{secret}"' if s == 1 else b'"plain"', {"Content-Type": "text/plain; profile=JSON"})),
    "text": _BodyMatchCase(("strict",), lambda s, _m: (b'{"password":"private","note":"private-note"}' if s == 1 else b"plain", {"Content-Type": "text/plain"}), redact_pointers=("/note",), replay_mode="ordered"),
    "gzip": _BodyMatchCase(("strict", "fingerprint", "ordered"), lambda s, m: (b'{"input":"same"}', {"Content-Type": "application/json"}) if s == 1 else (gzip.compress(b'{"input":"same"}'), {"Content-Type": "application/json", "Content-Encoding": "GZip" if m == "capture" else "gzip"})),
    "media": _BodyMatchCase(("ordered",), lambda s, _m: (b"{}", {"Content-Type": "application/json" if s == 1 else "application/problem+json"})),
    "multipart": _BodyMatchCase(("strict", "fingerprint", "ordered"), lambda s, _m: (b'--B1\r\nContent-Disposition: form-data; name="x"\r\n\r\nvalue\r\n--B1--\r\n', {"Content-Type": f"multipart/form-data; boundary=B{s}"})),
    "null": _BodyMatchCase(("ordered",), lambda s, m: (b"" if s == 1 else (b"null" if m == "capture" else b" null\r\n"), {"Content-Type": "application/json"})),
    "invalid_null": _BodyMatchCase(("ordered",), lambda s, m: (b"\vnull" if s == 1 else (b"null" if m == "capture" else b" null\r\n"), {"Content-Type": "application/json"})),
}


@pytest.mark.parametrize("name,match_mode", [(n, m) for n, case in _BODY_MATCH_CASES.items() for m in case.modes])
def test_body_matching_replays_in_reverse_order(tmp_path, name, match_mode):
    case = _BODY_MATCH_CASES[name]
    channel = TraceChannelConfig(protocol=case.protocol, match_mode=match_mode, order_scope="fingerprint",
                                 upstream_base_url="http://localhost", redact_json_pointers=list(case.redact_pointers))

    def send_batch(ep, mode, sizes):
        for size in sizes:
            payload, headers = case.make_request(size, mode)
            assert urlopen(Request(ep + "/embeddings", payload, headers), timeout=5).read() == case.make_response(size, mode)

    assert _mock_capture(
        tmp_path, "model", channel, lambda ep, _: send_batch(ep, "capture", [1, 2]),
        response_headers=dict(case.response_headers), response_bodies=[case.make_response(i, "capture") for i in (1, 2)],
    ).verify_and_collect().valid
    assert b"private" not in (tmp_path / "bundle/model/records.jsonl").read_bytes()
    replay = TraceRuntime.prepare(TraceRuntimeConfig(
        mode="replay-zero-delay", profile_id="test", bundle_path=str(tmp_path / "bundle"),
        channels={"model": channel.model_copy(update={"match_mode": case.replay_mode or match_mode})},
    ))
    with replay.activate() as bindings:
        send_batch(bindings.endpoints["model"], "replay", [2, 1])
    assert replay.verify_and_collect().valid


def test_mismatch_diagnostics_and_verification_reasons(tmp_path):
    channel = TraceChannelConfig(protocol="memory-http", match_mode="ordered", order_scope="session", upstream_base_url="http://localhost")
    assert _mock_capture(
        tmp_path, "memory", channel,
        lambda ep, _: urlopen(Request(ep + "/save", b'{"ok":true}', {"Content-Type": "application/json", "X-Trace-Session-Id": "session-1"}), timeout=5).read(),
    ).verify_and_collect().valid
    replay = TraceRuntime.prepare(TraceRuntimeConfig(mode="replay-zero-delay", profile_id="test", bundle_path=str(tmp_path / "bundle"), channels={}))
    with replay.activate() as bindings, pytest.raises(HTTPError, match="HTTP Error 409"):
        urlopen(Request(bindings.endpoints["memory"] + "/save", b"{}", {"Content-Type": "application/json", "X-Trace-Session-Id": "Bearer supersecret123"}), timeout=5)
    replay.collect(tmp_path / "run", replay.verify_and_collect())
    raw_mismatch = (tmp_path / "run/artifacts/trace_runtime/mismatch.jsonl").read_text()
    assert "supersecret123" not in raw_mismatch and "Bearer [REDACTED]" in raw_mismatch
    fp_replay = TraceRuntime.prepare(TraceRuntimeConfig(
        mode="replay-zero-delay", profile_id="test", bundle_path=str(tmp_path / "bundle"),
        channels={"memory": channel.model_copy(update={"order_scope": "fingerprint"})},
    ))
    with fp_replay.activate() as bindings, pytest.raises(HTTPError, match="HTTP Error 409"):
        urlopen(Request(bindings.endpoints["memory"] + "/unmatched", b'"hello"', {"Content-Type": "text/plain; profile=JSON"}), timeout=5)
    expected_key = matching_key(ProviderRequest(method="POST", path="/unmatched", headers={"content-type": "text/plain; profile=JSON"}, body="hello"), "ordered", TraceScope(), "fingerprint")
    assert fp_replay._mismatches[0]["matching_key"] == expected_key
    for mode, snap, reason in [
        ("replay-zero-delay", TraceCounterSnapshot(loaded=1, matched=1, remaining=0, queued=1), "m:queued=1"),
        ("capture", TraceCounterSnapshot(loaded=0), "m:loaded=0"),
        ("capture", TraceCounterSnapshot(loaded=2, matched=1), "m:loaded=2,matched=1"),
        ("replay-zero-delay", TraceCounterSnapshot(loaded=2, matched=1, remaining=0), "m:loaded=2,matched=1"),
    ]:
        assert trace_verification(TraceRuntimeSummary(mode=mode, valid=False, channels={"m": snap}))["reasons"] == [reason]


def test_stop_preserves_request_between_peek_and_busy_registration():
    runtime = TraceRuntime.prepare(TraceRuntimeConfig(
        mode="mock-fixed", profile_id="test", drain_timeout_seconds=5,
        channels={"embedding": TraceChannelConfig(protocol="openai-embeddings", match_mode="strict", order_scope="fingerprint")},
    ))
    runtime.start()
    server = runtime._servers["embedding"]
    begin, drain, peeked, draining = server.begin_request, server.wait_for_drain, Event(), Event()

    def pause_after_peek(conn, reader):
        orig = reader.peek
        with patch.object(reader, "peek", lambda n: (data := orig(n), data and (peeked.set(), draining.wait(3)))[0]):
            return begin(conn, reader)

    with patch.object(server, "begin_request", pause_after_peek), patch.object(
        server, "wait_for_drain", lambda timeout: (draining.set(), drain(timeout))[1]
    ), socket.create_connection(server.server_address, timeout=5) as client:
        body = b'{"input":["one"]}'
        client.sendall(b"POST /v1/embeddings HTTP/1.1\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body))
        assert peeked.wait(3) and server.counters(runtime, "embedding").active == 1
        stop = Thread(target=runtime.stop)
        stop.start()
        assert draining.wait(3)
        client.sendall(body)
        with http.client.HTTPResponse(client) as response:
            response.begin()
            assert response.status == 200 and len(json.loads(response.read())["data"]) == 1
        stop.join(timeout=5)
        assert not stop.is_alive()
    assert runtime.verify_and_collect().valid


def test_chat_and_embedding_capture_then_replay(tmp_path: Path):
    provider = ThreadingHTTPServer(("127.0.0.1", 0), _ProviderHandler)
    provider_thread = Thread(target=provider.serve_forever, daemon=True)
    provider_thread.start()
    upstream = f"http://127.0.0.1:{provider.server_address[1]}"
    bundle_path = tmp_path / "bundle"
    channels = {
        "memory_extract": TraceChannelConfig(
            protocol="openai-chat-completions",
            upstream_base_url=upstream,
            match_mode="fingerprint",
            order_scope="fingerprint",
        ),
        "embedding": TraceChannelConfig(
            protocol="openai-embeddings",
            upstream_base_url=upstream,
            match_mode="strict",
            order_scope="fingerprint",
        ),
    }
    capture = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="capture",
            profile_id="openai-compatible@1",
            output_path=str(bundle_path),
            channels=channels,
        )
    )

    try:
        with capture.activate() as bindings:
            chat_status, chat_body = _post(
                bindings.endpoints["memory_extract"] + "/v1/chat/completions",
                {"model": "chat", "messages": [{"role": "user", "content": "hello"}]},
                request_id="request-chat",
            )
            embedding_status, embedding_body = _post(
                bindings.endpoints["embedding"]
                + "/v1/embeddings?api_key=query-token-must-not-be-recorded",
                {"model": "embed", "input": ["hello", "world"]},
                request_id="request-embedding",
            )
    finally:
        provider.shutdown()
        provider.server_close()
        provider_thread.join(timeout=5)

    assert chat_status == embedding_status == 200
    assert capture.verify_and_collect().valid is True

    replay = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="replay-zero-delay",
            profile_id="openai-compatible@1",
            bundle_path=str(bundle_path),
            channels={
                name: config.model_copy(update={"upstream_base_url": None})
                for name, config in channels.items()
            },
        )
    )
    with replay.activate() as bindings:
        replay_chat_status, replay_chat_body = _post(
            bindings.endpoints["memory_extract"] + "/v1/chat/completions",
            {"model": "chat", "messages": [{"role": "user", "content": "hello"}]},
            request_id="replay-chat",
        )
        replay_embedding_status, replay_embedding_body = _post(
            bindings.endpoints["embedding"]
            + "/v1/embeddings?api_key=query-token-must-not-be-recorded",
            {"model": "embed", "input": ["hello", "world"]},
            request_id="replay-embedding",
        )

    summary = replay.verify_and_collect()
    assert replay_chat_status == replay_embedding_status == 200
    assert json.loads(chat_body)["choices"] == json.loads(replay_chat_body)["choices"]
    assert json.loads(replay_chat_body)["access_token"] == "[REDACTED]"
    assert replay_embedding_body == embedding_body
    assert summary.valid is True
    assert summary.channels["memory_extract"].matched == 1
    assert summary.channels["embedding"].remaining == 0

    records_text = (bundle_path / "memory_extract" / "records.jsonl").read_text(encoding="utf-8")
    assert "must-not-be-recorded" not in records_text
    assert "response-token-must-not-be-recorded" not in records_text
    embedding_records = (bundle_path / "embedding" / "records.jsonl").read_text(
        encoding="utf-8"
    )
    assert "query-token-must-not-be-recorded" not in embedding_records


def test_replay_can_derive_channels_from_bundle(tmp_path: Path):
    provider = ThreadingHTTPServer(("127.0.0.1", 0), _ProviderHandler)
    provider_thread = Thread(target=provider.serve_forever, daemon=True)
    provider_thread.start()
    bundle_path = tmp_path / "bundle"
    capture = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="capture",
            profile_id="openai-compatible@1",
            output_path=str(bundle_path),
            channels={
                "embedding": TraceChannelConfig(
                    protocol="openai-embeddings",
                    upstream_base_url=f"http://127.0.0.1:{provider.server_address[1]}",
                    match_mode="strict",
                    order_scope="fingerprint",
                )
            },
        )
    )
    try:
        with capture.activate() as bindings:
            _post(
                bindings.endpoints["embedding"] + "/v1/embeddings",
                {"model": "embed", "input": ["hello"]},
                request_id="capture-embedding",
            )
        capture.verify_and_collect()
    finally:
        provider.shutdown()
        provider.server_close()
        provider_thread.join(timeout=5)

    replay = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="replay-zero-delay",
            profile_id="openai-compatible@1",
            bundle_path=str(bundle_path),
            channels={},
        )
    )
    with replay.activate() as bindings:
        status, _body = _post(
            bindings.endpoints["embedding"] + "/v1/embeddings",
            {"model": "embed", "input": ["hello"]},
            request_id="replay-embedding",
        )

    assert status == 200
    assert replay.verify_and_collect().valid is True


def test_external_runtime_verifies_managed_server_identity_and_counters(tmp_path: Path):
    provider = ThreadingHTTPServer(("127.0.0.1", 0), _ProviderHandler)
    provider_thread = Thread(target=provider.serve_forever, daemon=True)
    provider_thread.start()
    bundle_path = tmp_path / "bundle"
    channel = TraceChannelConfig(
        protocol="openai-embeddings",
        upstream_base_url=f"http://127.0.0.1:{provider.server_address[1]}",
        match_mode="strict",
        order_scope="fingerprint",
    )
    capture = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="capture",
            profile_id="openai-compatible@1",
            output_path=str(bundle_path),
            channels={"embedding": channel},
        )
    )
    try:
        with capture.activate() as bindings:
            _post(
                bindings.endpoints["embedding"] + "/v1/embeddings",
                {"model": "embed", "input": ["hello"]},
                request_id="capture-embedding",
            )
        capture.verify_and_collect()
    finally:
        provider.shutdown()
        provider.server_close()
        provider_thread.join(timeout=5)

    managed = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="replay-zero-delay",
            profile_id="openai-compatible@1",
            bundle_path=str(bundle_path),
            channels={},
        )
    )
    managed.start()
    managed_endpoint = managed.bindings().endpoints["embedding"]
    external = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="replay-zero-delay",
            deployment="external",
            profile_id="openai-compatible@1",
            bundle_path=str(bundle_path),
            channels={
                "embedding": channel.model_copy(
                    update={"upstream_base_url": None, "listen_url": managed_endpoint + "/v1"}
                )
            },
        )
    )
    try:
        with patch.multiple(managed.config, mode="replay-with-delay", delay_scale=0):
            assert managed._health_payload("embedding")["delay_scale"] == 0
            with patch.object(external.config, "mode", "replay-with-delay"), pytest.raises(ValueError, match="delay_scale"):
                external.start()
        snapshot = type(managed._channel_snapshot("embedding"))
        with patch.object(snapshot, "model_dump_json", return_value='{"loaded":1,"remaining":1}'), pytest.raises(ValueError, match="counters incomplete"):
            external.start()
        external.start()
        status, _body = _post(
            external.bindings().endpoints["embedding"] + "/embeddings",
            {"model": "embed", "input": ["hello"]},
            request_id="external-replay",
        )
        external.stop()
        with patch.object(snapshot, "model_dump_json", return_value='{"loaded":1,"matched":1}'), pytest.raises(ValueError, match="counters incomplete"):
            external.verify_and_collect()
        with patch.object(snapshot, "model_dump_json", return_value=TraceCounterSnapshot(loaded=2, matched=2).model_dump_json()):
            mismatch = external.verify_and_collect()
        assert not mismatch.valid and "verification_reasons" not in mismatch.model_dump(mode="json")
        assert trace_verification(mismatch) == {"valid": False, "reasons": ["embedding:loaded=2,expected=1"]}
        summary = external.verify_and_collect()
        with socket.create_connection(managed._servers["embedding"].server_address, timeout=3) as conn:
            conn.sendall(b"POST /v1/embeddings HTTP/1.1\r\nExpect: 100-continue\r\nContent-Length: 8\r\n\r\n")
            assert b"100 Continue" in conn.recv(1024)
            pending = external.verify_and_collect()
            conn.sendall(b'{"a": 1}')
            assert b"409" in conn.recv(1024)
            assert pending.channels["embedding"].active == 1 and not pending.valid
    finally:
        managed.stop()

    assert status == 200
    assert summary.valid is True
    assert summary.channels["embedding"].matched == 1
    # External capture enforces matching policy parity even without a local bundle.
    cap_server = TraceRuntime.prepare(TraceRuntimeConfig(
        mode="capture", profile_id="openai-compatible@1", output_path=str(tmp_path / "ext-cap"),
        channels={"embedding": channel.model_copy(update={"match_mode": "ordered", "order_scope": "global"})},
    ))
    with cap_server.activate() as cap_bindings:
        for bad in ({"match_mode": "strict"}, {"match_mode": "ordered", "order_scope": "session"}):
            ext_cap = TraceRuntime.prepare(TraceRuntimeConfig(
                mode="capture", deployment="external", profile_id="openai-compatible@1",
                channels={"embedding": channel.model_copy(update={"upstream_base_url": None, "listen_url": cap_bindings.endpoints["embedding"], **bad})},
            ))
            with pytest.raises(ValueError, match="matching policy mismatch"):
                ext_cap.start()
        ext_cap = TraceRuntime.prepare(TraceRuntimeConfig(
            mode="capture", deployment="external", profile_id="openai-compatible@1",
            channels={"embedding": channel.model_copy(update={"upstream_base_url": None, "listen_url": cap_bindings.endpoints["embedding"], "match_mode": "ordered", "order_scope": "global"})},
        ))
        with patch.object(cap_server, "_channel_snapshot", return_value=TraceCounterSnapshot(loaded=2, matched=1)):
            cap_summary = ext_cap.verify_and_collect()
        assert not cap_summary.valid and trace_verification(cap_summary) == {"valid": False, "reasons": ["embedding:loaded=2,matched=1"]}


def test_mock_fixed_embedding_is_counted_without_bundle():
    runtime = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="mock-fixed",
            profile_id="openai-compatible@1",
            channels={
                "embedding": TraceChannelConfig(
                    protocol="openai-embeddings",
                    match_mode="strict",
                    order_scope="fingerprint",
                )
            },
        )
    )
    with runtime.activate() as bindings:
        status, body = _post(
            bindings.endpoints["embedding"] + "/v1/embeddings",
            {"model": "embed", "input": ["one", "two"]},
            request_id="mock-1",
        )

    assert status == 200
    assert len(json.loads(body)["data"]) == 2
    summary = runtime.verify_and_collect()
    assert summary.valid is True
    assert summary.channels["embedding"].matched == 1


def test_capture_with_no_requests_is_invalid(tmp_path: Path):
    runtime = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="capture",
            profile_id="openai-compatible@1",
            output_path=str(tmp_path / "bundle"),
            channels={
                "embedding": TraceChannelConfig(
                    protocol="openai-embeddings",
                    upstream_base_url="http://127.0.0.1:9",
                    match_mode="strict",
                    order_scope="fingerprint",
                )
            },
        )
    )

    with runtime.activate():
        pass

    summary = runtime.verify_and_collect()
    assert summary.valid is False
    assert summary.channels["embedding"].loaded == 0


def test_capture_decompresses_and_redacts_gzip_response(tmp_path: Path):
    provider = ThreadingHTTPServer(("127.0.0.1", 0), _GzipProviderHandler)
    provider_thread = Thread(target=provider.serve_forever, daemon=True)
    provider_thread.start()
    bundle_path = tmp_path / "bundle"
    runtime = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="capture",
            profile_id="openai-compatible@1",
            output_path=str(bundle_path),
            channels={
                "agent_chat": TraceChannelConfig(
                    protocol="openai-responses",
                    upstream_base_url=f"http://127.0.0.1:{provider.server_address[1]}",
                    match_mode="ordered",
                    order_scope="session",
                )
            },
        )
    )

    try:
        with runtime.activate() as bindings:
            request = Request(
                bindings.endpoints["agent_chat"] + "/v1/responses",
                data=b'{"input":"hello"}',
                method="POST",
                headers={
                    "content-type": "application/json",
                    "accept-encoding": "gzip",
                    "x-trace-session-id": "session-1",
                },
            )
            with urlopen(request, timeout=5) as response:
                assert response.status == 200
                assert json.loads(gzip.decompress(response.read()))["access_token"].startswith(
                    "gzip-response-token"
                )
        summary = runtime.verify_and_collect()
    finally:
        provider.shutdown()
        provider.server_close()
        provider_thread.join(timeout=5)

    record = load_bundle(bundle_path).records["agent_chat"][0]
    recorded_body = base64.b64decode(record.response.raw_body_base64)
    assert summary.valid is True
    assert record.response.headers.get("content-encoding") is None
    assert json.loads(recorded_body)["access_token"] == "[REDACTED]"
    assert b"gzip-response-token-must-not-be-recorded" not in recorded_body


def test_trace_runtime_rejects_oversized_request_body():
    runtime = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="mock-fixed",
            profile_id="openai-compatible@1",
            channels={
                "embedding": TraceChannelConfig(
                    protocol="openai-embeddings",
                    match_mode="strict",
                    order_scope="fingerprint",
                    max_body_bytes=8,
                )
            },
        )
    )
    with runtime.activate() as bindings:
        request = Request(
            bindings.endpoints["embedding"] + "/v1/embeddings",
            data=b'{"input":["too large"]}',
            method="POST",
            headers={"content-type": "application/json"},
        )
        try:
            urlopen(request, timeout=5)
        except HTTPError as exc:
            assert exc.code == 413
            assert json.loads(exc.read())["error"]["type"] == "trace_request_too_large"
        else:
            raise AssertionError("oversized request was accepted")


def test_trace_runtime_accepts_chunked_request_body():
    runtime = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="mock-fixed",
            drain_timeout_seconds=2,
            profile_id="openai-compatible@1",
            channels={
                "embedding": TraceChannelConfig(
                    protocol="openai-embeddings",
                    match_mode="strict",
                    order_scope="fingerprint",
                )
            },
        )
    )
    with runtime.activate() as bindings:
        endpoint = bindings.endpoints["embedding"]
        idle = socket.create_connection(runtime._servers["embedding"].server_address, timeout=3)
        connection = http.client.HTTPConnection(
            endpoint.removeprefix("http://"), timeout=5
        )
        connection.request(
            "POST",
            "/v1/embeddings",
            body=iter([b'{"input":["one"]}']),
            headers={"content-type": "application/json"},
            encode_chunked=True,
        )
        response = connection.getresponse()
        payload = json.loads(response.read())
    with idle:
        assert idle.recv(1) == b""
    connection.close()

    assert response.status == 200
    assert len(payload["data"]) == 1


def test_capture_returns_502_and_invalidates_run_when_upstream_is_unavailable(
    tmp_path: Path,
):
    reserved = socket.socket()
    reserved.bind(("127.0.0.1", 0))
    unavailable_port = reserved.getsockname()[1]
    reserved.close()
    runtime = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="capture",
            profile_id="openai-compatible@1",
            output_path=str(tmp_path / "bundle"),
            channels={
                "embedding": TraceChannelConfig(
                    protocol="openai-embeddings",
                    upstream_base_url=f"http://127.0.0.1:{unavailable_port}",
                    match_mode="strict",
                    order_scope="fingerprint",
                    request_timeout_seconds=1,
                )
            },
        )
    )
    with runtime.activate() as bindings:
        request = Request(
            bindings.endpoints["embedding"] + "/v1/embeddings",
            data=b'{"input":["one"]}',
            method="POST",
            headers={"content-type": "application/json"},
        )
        try:
            urlopen(request, timeout=5)
        except HTTPError as exc:
            assert exc.code == 502
            assert json.loads(exc.read())["error"]["type"] == "trace_upstream_error"
        else:
            raise AssertionError("unavailable upstream did not return 502")

    summary = runtime.verify_and_collect()
    assert summary.valid is False
    assert summary.channels["embedding"].errors == 1


def test_capture_does_not_record_success_when_client_disconnects(tmp_path: Path):
    provider = ThreadingHTTPServer(("127.0.0.1", 0), _ProviderHandler)
    provider_thread = Thread(target=provider.serve_forever, daemon=True)
    provider_thread.start()
    runtime = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="capture",
            profile_id="openai-compatible@1",
            output_path=str(tmp_path / "bundle"),
            channels={
                "embedding": TraceChannelConfig(
                    protocol="openai-embeddings",
                    upstream_base_url=f"http://127.0.0.1:{provider.server_address[1]}",
                    match_mode="strict",
                    order_scope="fingerprint",
                )
            },
        )
    )

    class DisconnectedHandler:
        path = "/v1/embeddings"

        def _write_response(self, status, headers, body):
            raise BrokenPipeError("client disconnected")

    try:
        with pytest.raises(BrokenPipeError):
            runtime._capture(
                DisconnectedHandler(),
                "embedding",
                {"content-type": "application/json", "x-request-id": "disconnect"},
                b'{"input":["one"]}',
            )
    finally:
        provider.shutdown()
        provider.server_close()
        provider_thread.join(timeout=5)

    summary = runtime.verify_and_collect()
    assert summary.valid is False
    assert summary.channels["embedding"].loaded == 0
    assert summary.channels["embedding"].errors == 1


def test_replay_response_failure_updates_error_and_active_counters(tmp_path: Path):
    provider = ThreadingHTTPServer(("127.0.0.1", 0), _ProviderHandler)
    provider_thread = Thread(target=provider.serve_forever, daemon=True)
    provider_thread.start()
    bundle_path = tmp_path / "bundle"
    channel = TraceChannelConfig(
        protocol="openai-embeddings",
        upstream_base_url=f"http://127.0.0.1:{provider.server_address[1]}",
        match_mode="strict",
        order_scope="fingerprint",
    )
    capture = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="capture",
            profile_id="openai-compatible@1",
            output_path=str(bundle_path),
            channels={"embedding": channel},
        )
    )
    try:
        with capture.activate() as bindings:
            _post(
                bindings.endpoints["embedding"] + "/v1/embeddings",
                {"model": "embed", "input": ["one"]},
                request_id="capture",
            )
        capture.verify_and_collect()
    finally:
        provider.shutdown()
        provider.server_close()
        provider_thread.join(timeout=5)

    replay = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="replay-zero-delay",
            profile_id="openai-compatible@1",
            bundle_path=str(bundle_path),
            channels={
                "embedding": channel.model_copy(update={"upstream_base_url": None})
            },
        )
    )

    class DisconnectedHandler:
        path = "/v1/embeddings"

        def _write_response(self, status, headers, body):
            raise BrokenPipeError("client disconnected")

    with pytest.raises(BrokenPipeError):
        replay._replay(
            DisconnectedHandler(),
            "embedding",
            {"content-type": "application/json", "x-request-id": "replay"},
            b'{"model":"embed","input":["one"]}',
        )

    snapshot = replay.verify_and_collect().channels["embedding"]
    assert snapshot.matched == 1
    assert snapshot.errors == 1
    assert snapshot.active == 0


def test_trace_runtime_stop_waits_for_active_capture_request(tmp_path: Path):
    entered = Event()
    release = Event()

    class BlockingProvider(BaseHTTPRequestHandler):
        def do_POST(self):
            size = int(self.headers["content-length"])
            self.rfile.read(size)
            entered.set()
            release.wait(timeout=5)
            body = b'{"data":[{"embedding":[1.0]}]}'
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    provider = ThreadingHTTPServer(("127.0.0.1", 0), BlockingProvider)
    provider_thread = Thread(target=provider.serve_forever, daemon=True)
    provider_thread.start()
    runtime = TraceRuntime.prepare(
        TraceRuntimeConfig(
            mode="capture",
            profile_id="openai-compatible@1",
            output_path=str(tmp_path / "bundle"),
            drain_timeout_seconds=5,
            channels={
                "embedding": TraceChannelConfig(
                    protocol="openai-embeddings",
                    concurrency=1,
                    upstream_base_url=f"http://127.0.0.1:{provider.server_address[1]}",
                    match_mode="strict",
                    order_scope="fingerprint",
                )
            },
        )
    )
    runtime.start()
    endpoint = runtime.bindings().endpoints["embedding"] + "/v1/embeddings"
    server = runtime._servers["embedding"]
    client = socket.create_connection(server.server_address, timeout=5)
    request = b"POST /v1/embeddings HTTP/1.1\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
    client.sendall(request * 2)
    assert entered.wait(timeout=5)
    second = Thread(target=_post, args=(endpoint, {"model": "embed", "input": ["two"]}), kwargs={"request_id": "capture-two"})
    second.start()
    assert server._queued.wait(2)
    stop_thread = Thread(target=runtime.stop)
    stop_thread.start()
    assert server._stopping.wait(2)
    assert stop_thread.is_alive()
    release.set()
    with client, client.makefile("rb") as replies:
        responses = replies.read()
    second.join(timeout=5)
    stop_thread.join(timeout=5)
    provider.shutdown()
    provider.server_close()
    provider_thread.join(timeout=5)

    assert responses.count(b"HTTP/1.1 200") == 2
    assert not stop_thread.is_alive()
    assert runtime._channel_snapshot("embedding").loaded == 3
    assert runtime.verify_and_collect().valid is True
