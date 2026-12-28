import base64
from collections import UserDict
import json
from unittest.mock import patch
from urllib.parse import quote

import pytest

from memory_bench_platform.trace_runtime import identity
from memory_bench_platform.trace_runtime.matching import ReplayMatcher
from memory_bench_platform.trace_runtime.protocol import ProviderRequest, ProviderResponse, TraceMatching, TraceScope, TraceStreamFrame
from test_trace_matching import _embedding_record


def record():
    inner = json.dumps({"current_user": "mbp-user-" + "a" * 24, "messages": [{"role": "user", "content": "fact 42", "id": "msg_" + "a" * 12}]})
    body = {"model": "deepseek-flash", "temperature": 0.7, "messages": [{"role": "user", "content": "Select the memory types needed.\nRuntime input (JSON):\n" + inner}]}
    return _embedding_record(1).model_copy(update={
        "matching": TraceMatching(mode="strict", key_version="openai-chat-completions/1", key="test", metadata_message=0),
        "channel": "llm", "protocol": "openai-chat-completions",
        "request": ProviderRequest(method="POST", path="/v1/chat/completions", body=body),
        "response": ProviderResponse(status=200, body={"id": "msg_" + "a" * 12}),
    })


def changed(r, text):
    req = r.request.model_copy(deep=True)
    raw = json.dumps(req.body["messages"]).replace("mbp-user-" + "a" * 24, "mbp-user-" + "b" * 24)
    req.body["messages"] = json.loads(raw.replace("msg_" + "a" * 12, "msg_" + "b" * 12).replace("fact 42", text))
    return req


def matcher(*records, copies=1, mode="strict"):
    return ReplayMatcher(records=records, match_mode=mode, copies=copies, identity_policy="ogmemory-ids/1")


@pytest.mark.parametrize("ambiguous", [False, True])
def test_identity_exact_candidates_keep_their_own_responses(ambiguous):
    a, b = record(), record()
    b.request.body = json.loads(json.dumps(a.request.body).replace("a" * 12, "d" * 12))
    a.response, b.response = (ProviderResponse(status=200, body={"answer": name}) for name in "AB")
    m = matcher(a, b)
    if ambiguous:
        assert m.match(changed(a, "fact 42"), TraceScope()) is None
        assert m.snapshot().remaining == 2 and m.snapshot().mismatched == 1
    assert m.match(b.request, TraceScope()).response.body_bytes() == b.response.body_bytes()
    assert m.match(changed(a, "fact 42") if ambiguous else a.request, TraceScope()).response.body_bytes() == a.response.body_bytes()
    assert m.snapshot().matched == 2 and m.snapshot().mismatched == int(ambiguous)


@pytest.mark.parametrize("count", [8, 32])
def test_identity_normalization_work_is_linear_in_distinct_requests(count):
    records = [record() for _ in range(count)]
    for index, r in enumerate(records):
        r.request.body["temperature"] = index / count
    with patch.object(identity, "shape_of", wraps=identity.shape_of) as shape:
        m = matcher(*records, copies=2)
        for r in reversed(records):
            assert all(m.match(changed(r, "fact 42"), TraceScope()) is not None for _ in range(2))
        assert shape.call_count <= 3 * count
    assert m.snapshot().matched == 2 * count and m.snapshot().remaining == 0


def test_identity_proposals_extend_bindings_without_copying_history():
    class LookupOnly(UserDict):
        def __iter__(self):
            raise AssertionError("proposal traversed all historical bindings")

    def req(ch):
        return {"messages": [{"role": "user", "id": "msg_" + ch * 12, "content": "same"}]}

    b = identity.IdentityBindings()
    b.commit(b.propose(req("a"), req("b")))
    b.forward, b.reverse = LookupOnly(b.forward), LookupOnly(b.reverse)
    assert b.propose(req("a"), req("c")) is None and b.propose(req("a"), req("b")) == ({}, {})
    b.commit(b.propose(req("c"), req("d")))
    assert b.forward["msg_" + "b" * 12] == "msg_" + "a" * 12 and b.reverse["msg_" + "c" * 12] == "msg_" + "d" * 12


@pytest.mark.parametrize("kind", ["archive", "memory", "unknown"])
def test_encoded_provenance_matches_and_restores_all_ids(kind):
    def sample(user, archive, chars):
        ids = ["msg_" + ch * 12 for ch in chars]
        uri = "ctx://memory-bench-" + "c" * 24 + "/users/" + user + "/memories/entities/mbp-user-" + "a" * 24
        source, detail = (archive, ",".join(ids)) if kind == "archive" else (uri, "field:detail")
        ref = "prov:2:custom:" + ids[0] if kind == "unknown" else f"prov:1:{kind}:{quote(source, safe='')}:{quote(detail, safe='')}"
        data = {"current_user": user, "archive_id": archive, "draft": {"provenance_ids": [ref]},
                "messages": [{"role": "user", "id": i, "content": "same fact"} for i in ids]}
        r = record()
        r.request.body["messages"][0]["content"] = "Decide identity only for these topic memories\n" + json.dumps(data)
        return r, ref

    r, before = sample("mbp-user-" + "a" * 24, "20261208_123456_aaaaaaaa", "ab")
    actual, after = sample("mbp-user-" + "b" * 24, "20261209_123456_bbbbbbbb", "cd")
    if kind == "unknown":
        assert matcher(r).match(actual.request, TraceScope()) is None
        return
    r.response = ProviderResponse(status=200, body={"choices": [{"message": {"tool_calls": [{
        "function": {"name": "extract_entity", "arguments": json.dumps({"provenance_ids": [before], "content": before})}
    }]}}]})
    restored = json.loads(matcher(r).match(actual.request, TraceScope()).response.body_bytes())
    assert json.loads(restored["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]) == {"provenance_ids": [after], "content": before}


@pytest.mark.parametrize("what", ["content", "model", "temperature", "path"])
def test_business_or_protocol_changes_cannot_match(what):
    r, req = record(), changed(record(), "fact 43" if what == "content" else "fact 42")
    if what in ("model", "temperature"):
        req.body[what] = "other" if what == "model" else 0
    if what == "path":
        req.path = "/other"
    m = matcher(r)
    assert m.match(req, TraceScope()) is None and m.snapshot().mismatched == 1 and m.snapshot().remaining == 1
    assert m.match(changed(r, "fact 42"), TraceScope()) is not None
    with pytest.raises(ValueError):
        matcher(r, mode="compat")


@pytest.mark.parametrize("role", ["user", "system", "developer"])
@pytest.mark.parametrize("template", [False, True])
def test_id_like_business_text_is_not_metadata(role, template):
    r = record()
    r.matching = None
    msg = r.request.body["messages"][0]
    msg["role"] = role
    if not template:
        msg["content"] = "My password hint is msg_aaaaaaaaaaaa"
    m = matcher(r)
    assert m.match(changed(r, "fact 42"), TraceScope()) is None and m.match(r.request, TraceScope()) is not None


@pytest.mark.parametrize("prefix", [b"", b"event: update\r\ndata:\rdata:\n: comment\nid: 3\r\ndata: "])
def test_identity_preserves_json_literals(prefix):
    raw = prefix + b'{"id": "msg_aaaaaaaaaaaa", "logprob": -0.12345678901234567899, "content":"\\u0061"}\r\n\r\n'
    b = identity.IdentityBindings()
    b.reverse["msg_aaaaaaaaaaaa"] = "msg_bbbbbbbbbbbb"
    assert b.response(ProviderResponse(status=200, raw_body_base64=base64.b64encode(raw).decode("ascii"))).body_bytes() == raw.replace(b"a" * 12, b"b" * 12)


def test_streaming_sse_tool_arguments_restore_once():
    r, before_msg, after_msg = record(), "msg_" + "a" * 12, "msg_" + "b" * 12
    before_ref = f"prov:1:archive:20261208_123456_aaaaaaaa:{before_msg}"
    after_ref = f"prov:1:archive:20261208_123456_aaaaaaaa:{after_msg}"
    args = json.dumps({"provenance_ids": [before_ref], "content": before_ref})
    split = args.index(before_msg) + 6
    raw_frames = [
        b"", b"\xff\xfe\r\n\r\n",
        f'data: {json.dumps({"id": before_msg, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": before_msg, "function": {"name": "extract_", "arguments": args[:split]}}]}}]})}\n\n'.encode(),
        f'data: {json.dumps({"id": before_msg, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"name": "entity", "arguments": args[split:]}}]}}]})}\n\n'.encode(),
        b"data: [DONE]\n\n",
    ]
    frames = [TraceStreamFrame(ordinal=i, raw_base64=base64.b64encode(raw).decode("ascii")) for i, raw in enumerate(raw_frames, 1)]
    r.response = ProviderResponse.from_stream_frames(status=200, headers={"content-type": "text/event-stream"}, frames=frames, body=["stale"])
    restored = matcher(r).match(changed(r, "fact 42"), TraceScope()).response
    out = [f.body_bytes() for f in restored.stream_frames]
    assert restored.body is None and restored.body_bytes() == b"".join(out)
    assert out[0] == b"" and out[1] == b"\xff\xfe\r\n\r\n" and out[4] == b"data: [DONE]\n\n"
    chunks = [json.loads(raw.removeprefix(b"data: ")) for raw in out[2:4]]
    assert [c["id"] for c in chunks] == [after_msg, after_msg] and chunks[0]["choices"][0]["delta"]["tool_calls"][0]["id"] == after_msg
    funcs = [c["choices"][0]["delta"]["tool_calls"][0]["function"] for c in chunks]
    assert funcs[0]["name"] + funcs[1]["name"] == "extract_entity"
    assert json.loads(funcs[0]["arguments"] + funcs[1]["arguments"]) == {"provenance_ids": [after_ref], "content": before_ref}
