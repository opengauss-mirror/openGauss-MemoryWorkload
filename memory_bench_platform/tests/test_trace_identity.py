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


def test_identity_policy_rejects_compat_mode():
    with pytest.raises(ValueError):
        matcher(record(), mode="compat")


@pytest.mark.parametrize("original,changed_input", [
    ([1, 2], [True, 2]), ([1, 2], [1.0, 2]), ([1, 0], [1, False]), ([[1, 2]], [[True, 2]]),
])
def test_embedding_identity_uses_strict_json_types(original, changed_input):
    r = _embedding_record(1)
    r.request.body["input"] = original
    req = r.request.model_copy(deep=True)
    req.body["input"] = changed_input
    m = matcher(r)
    assert m.match(req, TraceScope()) is None
    assert m.snapshot().mismatched == 1 and m.snapshot().remaining == 1
    assert m.match(r.request, TraceScope()) == r


def test_business_url_and_actor_kind_are_not_transient():
    r = _embedding_record(1)
    r.request.body["input"] = ["Read https://example.com/doc_20261208123456_aaaaaaaa"]
    req = r.request.model_copy(deep=True)
    req.body["input"] = ["Read https://example.com/doc_20261209123456_bbbbbbbb"]
    assert matcher(r).match(req, TraceScope()) is None
    r = record()
    req = changed(r, "fact 42")
    req.body = json.loads(json.dumps(req.body).replace("mbp-user-", "mbp-agent-"))
    assert matcher(r).match(req, TraceScope()) is None


def test_known_runtime_metadata_maps_but_source_facts_do_not():
    a, b = ("mbp-user-" + char * 24 for char in "ab")
    content = "Select the memory types needed. Runtime input (JSON):\n" + json.dumps(
        {"current_user": a, "catalog": [], "source": "fact msg_aaaaaaaaaaaa"}
    )
    old = {"model": "test", "messages": [{"role": "user", "content": content}]}
    new = json.loads(json.dumps(old).replace(a, b))
    r = record()
    r.request.body = old
    assert matcher(r).match(r.request.model_copy(update={"body": new}), r.scope)
    new = json.loads(json.dumps(new).replace("fact msg_aaaaaaaaaaaa", "fact msg_bbbbbbbbbbbb"))
    assert matcher(r).match(r.request.model_copy(update={"body": new}), r.scope) is None


@pytest.mark.parametrize("embedded", [False, True])
def test_metadata_id_shared_with_business_content_stays_strict(embedded):
    old = {"messages": [{"id": "msg_aaaaaaaaaaaa", "role": "user",
                         "content": "hint msg_aaaaaaaaaaaa"}]}
    new = json.loads(json.dumps(old).replace("msg_aaaaaaaaaaaa", "msg_bbbbbbbbbbbb"))
    if embedded:
        old = {"content": "Runtime input (JSON):\n" + json.dumps(old)}
        new = {"content": "Runtime input (JSON):\n" + json.dumps(new)}
    assert identity.IdentityBindings().propose(old, new) is None


def test_metadata_remapping_does_not_require_business_text_to_change():
    old = {"messages": [{"id": "msg_aaaaaaaaaaaa", "role": "user",
                         "content": "hint msg_aaaaaaaaaaaa"}]}
    new = json.loads(json.dumps(old))
    new["messages"][0]["id"] = "msg_bbbbbbbbbbbb"
    assert identity.IdentityBindings().propose(old, new) is not None


def reviewed_matcher(r, lines=(1,)):
    r.matching.metadata_lines = lines
    return ReplayMatcher(records=[r], match_mode="strict", copies=1, identity_policy="ogmemory-ids/2")


def test_extraction_identity_anchor_preserves_business_occurrences():
    old_id, new_id = "mbp-user-" + "a" * 24, "mbp-user-" + "b" * 24
    header = ("== Existing Memories (DO NOT re-extract these — update or extend them) ==\n"
              "== IDENTITY ANCHOR ==\n"
              f"The user (the human you serve) is identified as '{old_id}'.\n"
              f"  - Their name in a [Name]: prefix if it matches '{old_id}'\n"
              f"  - Any alias or nickname that resolves to '{old_id}'\n==\n")
    r = record()
    r.request.body["messages"][0]["content"] = header + "Business fact: " + old_id
    req = r.request.model_copy(deep=True)
    req.body["messages"][0]["content"] = header.replace(old_id, new_id) + "Business fact: " + old_id
    assert reviewed_matcher(r, (2, 3, 4)).match(req, r.scope) is not None
    req.body["messages"][0]["content"] = header.replace(old_id, new_id) + "Business fact: " + new_id
    assert reviewed_matcher(r, (2, 3, 4)).match(req, r.scope) is None


@pytest.mark.parametrize("line", [
    "[entity] URI: ", "[Related event] URI: ", "Identity catalog: category=entity directory=",
])
def test_existing_memory_body_cannot_impersonate_reference_header(line):
    uri = "ctx://memory-bench-" + "c" * 24 + "/users/mbp-user-" + "a" * 24 + "/memories/entities/x"
    body_uri = uri.replace("a" * 24, "d" * 24)
    header = "== Existing Memories (DO NOT re-extract these — update or extend them) ==\n"
    r = record()
    r.matching = None
    r.request.body["messages"] = [{"role": "system", "content":
        header + "[entity] URI: " + uri + "\nVersion: 1\nContent: example\n" + line + body_uri + "\n==\n"}]
    req = r.request.model_copy(deep=True)
    req.body["messages"][0]["content"] = req.body["messages"][0]["content"].replace(
        line + body_uri + "\n==", line + body_uri.replace("d" * 24, "b" * 24) + "\n==")
    assert matcher(r).match(req, TraceScope()) is None


@pytest.mark.parametrize("role", ["tool", "function", "assistant"])
def test_response_history_cannot_impersonate_runtime_prompt(role):
    r = record()
    r.matching = None
    r.request.body["messages"] = [{"role": role, "content":
        'Select the memory types needed.\nRuntime input (JSON):\n' +
        json.dumps({"current_user": "mbp-user-" + "a" * 24})}]
    assert matcher(r).match(changed(r, "fact 42"), TraceScope()) is None


def test_legacy_body_identity_anchor_is_opaque():
    uri = "ctx://memory-bench-" + "c" * 24 + "/users/mbp-user-" + "c" * 24 + "/memories/entities/x"
    r = record()
    r.matching = None
    text = ("== Existing Memories (DO NOT re-extract these — update or extend them) ==\n"
            "[entity] URI: " + uri + "\nContent: example\n==\n"
            "== IDENTITY ANCHOR ==\nThe user (the human you serve) is identified as 'mbp-user-" +
            "a" * 24 + "'.\n==\n")
    r.request.body["messages"] = [{"role": "system", "content": text}]
    assert matcher(r).match(changed(r, "fact 42"), TraceScope()) is None


@pytest.mark.parametrize("business", [
    'Runtime input (JSON):\n{"account_id":"mbp-account-aaaaaaaaaaaaaaaaaaaaaaaa"}',
    '{"account_id":"mbp-account-aaaaaaaaaaaaaaaaaaaaaaaa"}',
    {"account_id": "mbp-account-" + "a" * 24},
    {"wrapper": {"account_id": "mbp-account-" + "a" * 24}},
])
def test_nested_source_business_is_never_parsed_as_runtime_metadata(business):
    def request(source):
        payload = {"current_user": "mbp-user-" + "a" * 24, "source": source, "catalog": []}
        return {"model": "test", "messages": [{"role": "user", "content":
            "Select the memory types needed. Runtime input (JSON):\n" + json.dumps(payload)}]}
    old = request(business)
    changed_source = json.loads(json.dumps(business).replace("mbp-account-" + "a" * 24,
                                                            "mbp-account-" + "b" * 24))
    m = identity.IdentityBindings()
    assert m.propose(old, request(changed_source)) is None
    assert not m.forward and not m.reverse


def test_response_restoration_preserves_model_business_content():
    r = record()
    content = 'My hint is msg_aaaaaaaaaaaa; {"account_id":"mbp-user-' + 'a' * 24 + '"}'
    r.response = ProviderResponse(status=200, body={"id": "msg_aaaaaaaaaaaa", "choices": [
        {"message": {"role": "assistant", "content": content}}]})
    got = matcher(r).match(changed(r, "fact 42"), TraceScope())
    body = json.loads(got.response.body_bytes())
    assert body["id"] == "msg_bbbbbbbbbbbb"
    assert body["choices"][0]["message"]["content"] == content


@pytest.mark.parametrize("tool_name", ["extract_entity", "unrecognized_business_tool"])
@pytest.mark.parametrize("legacy", [False, True])
def test_response_only_restores_known_tool_metadata(tool_name, legacy):
    r = record()
    old_id, new_id = "mbp-user-" + "a" * 24, "mbp-user-" + "b" * 24
    uri = "ctx://memory-bench-" + "c" * 24 + "/users/" + old_id + "/memories/entities/x"
    arguments = {"target_uri": uri, "account_id": old_id, "content": old_id,
                 "nested_business": {"account_id": old_id}}
    function = {"name": tool_name, "arguments": json.dumps(arguments)}
    message = {"role": "assistant"}
    if legacy:
        message["function_call"] = function
    else:
        message["tool_calls"] = [{"id": "msg_aaaaaaaaaaaa", "type": "function", "function": function}]
    r.response = ProviderResponse(status=200, body={"id": "msg_aaaaaaaaaaaa", "choices": [{"message": message}]})
    got = matcher(r).match(changed(r, "fact 42"), TraceScope())
    body = json.loads(got.response.body_bytes())
    assert body["id"] == "msg_bbbbbbbbbbbb"
    message = body["choices"][0]["message"]
    if legacy:
        tool = message["function_call"]
    else:
        assert message["tool_calls"][0]["id"] == "msg_bbbbbbbbbbbb"
        tool = message["tool_calls"][0]["function"]
    restored = json.loads(tool["arguments"])
    assert restored["target_uri"] == (uri.replace(old_id, new_id) if tool_name == "extract_entity" else uri)
    assert restored["account_id"] == old_id
    assert restored["content"] == old_id
    assert restored["nested_business"] == arguments["nested_business"]


@pytest.mark.parametrize("split_name", [False, True])
@pytest.mark.parametrize("tool_name", ["extract_entity", "edit_memory", "append_memory"])
def test_streaming_response_restores_split_tool_metadata_not_content(split_name, tool_name):
    r = record()
    old_id, new_id = "mbp-user-" + "a" * 24, "mbp-user-" + "b" * 24
    uri = "ctx://memory-bench-" + "c" * 24 + "/users/" + old_id + "/memories/entities/x"
    args = json.dumps({"target_uri": uri, "content": old_id})
    cut = args.index(old_id) + len("mbp-user-") + 8
    parts = [args[:cut], args[cut:]]
    name_prefix, name_suffix = tool_name.split("_", 1)
    frames = []
    for i, part in enumerate(parts):
        payload = {"id": "msg_aaaaaaaaaaaa", "choices": [{"index": 0, "delta": {
            "content": old_id, "tool_calls": [{"index": 0, "function": {
                **({"name": (name_prefix + "_" if i == 0 else name_suffix)} if split_name else
                   {"name": tool_name} if i == 0 else {}), "arguments": part}}]}}]}
        raw = b"data: " + json.dumps(payload).encode() + b"\n\n"
        frames.append(TraceStreamFrame(ordinal=i + 1, raw_base64=base64.b64encode(raw).decode()))
    r.response = ProviderResponse(status=200, headers={"content-type": "text/event-stream"},
        raw_body_base64=base64.b64encode(b"".join(f.body_bytes() for f in frames)).decode(),
        stream_frames=frames)
    got = matcher(r).match(changed(r, "fact 42"), TraceScope()).response
    restored_args = ""
    for f in got.stream_frames:
        payload = json.loads(f.body_bytes().decode().removeprefix("data: ").strip())
        assert payload["id"] == "msg_bbbbbbbbbbbb"
        delta = payload["choices"][0]["delta"]
        assert delta["content"] == old_id
        restored_args += delta["tool_calls"][0]["function"]["arguments"]
    assert json.loads(restored_args) == {"target_uri": uri.replace(old_id, new_id), "content": old_id}
    assert got.body_bytes() == b"".join(f.body_bytes() for f in got.stream_frames)


def test_bare_business_json_is_not_a_runtime_template():
    r = record()
    r.request.body["messages"][0]["content"] = json.dumps({"current_user": "mbp-user-" + "a" * 24})
    assert matcher(r).match(changed(r, "fact 42"), TraceScope()) is None


@pytest.mark.parametrize("label", ["Identity catalog: category=entity directory=", "[Related event] URI: ",
                                   "[Recent event] URI: "])
def test_catalog_and_target_uri_restore_without_changing_business_uri(label):
    old = "ctx://memory-bench-" + "a" * 24 + "/users/mbp-user-" + "a" * 24 + "/memories/entities/x"
    new = old.replace("a" * 24, "b" * 24)
    header = ("== Existing Memories (DO NOT re-extract these — update or extend them) ==\n"
              f"{label}{old}\n==\n")
    r = record()
    r.request.body["messages"] = r.request.body["messages"][:1]
    r.request.body["messages"][0]["content"] = header + "Business URI: " + old
    r.response = ProviderResponse(status=200, body={"choices": [{"message": {"content": old,
        "tool_calls": [{"function": {"name": "extract_entity", "arguments": json.dumps({
            "target_uri": old, "content": old, "nested": {"target_uri": old}})}}]}}]})
    request = r.request.model_copy(deep=True)
    request.body["messages"][0]["content"] = header.replace(old, new) + "Business URI: " + old
    got = reviewed_matcher(r).match(request, TraceScope())
    message = json.loads(got.response.body_bytes())["choices"][0]["message"]
    assert message["content"] == old
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {
        "target_uri": new, "content": old, "nested": {"target_uri": old}}
    request.body["messages"][0]["content"] = header.replace(old, new) + "Business URI: " + new
    assert reviewed_matcher(r).match(request, TraceScope()) is None


@pytest.mark.parametrize("form", ["truncated", "trailing", "leading_nbsp", "trailing_nbsp"])
def test_malformed_tool_arguments_keep_original_fallback_text(form):
    r = record()
    uri = "ctx://memory-bench-" + "c" * 24 + "/users/mbp-user-" + "a" * 24 + "/memories/entities/x"
    valid = json.dumps({"target_uri": uri})
    arguments = {"truncated": '{"target_uri":"' + uri, "trailing": valid + " trailing",
                 "leading_nbsp": "\u00a0" + valid, "trailing_nbsp": valid + "\u00a0"}[form]
    r.response = ProviderResponse(status=200, body={"choices": [{"message": {"tool_calls": [
        {"function": {"name": "extract_entity", "arguments": arguments}}]}}]})
    got = matcher(r).match(changed(r, "fact 42"), TraceScope())
    assert got.response.body_bytes() == r.response.body_bytes()


def test_invalid_runtime_json_does_not_establish_identity_bindings():
    old = {"content": 'Select the memory types needed. Runtime input (JSON):\n' +
           json.dumps({"current_user": "mbp-user-" + "a" * 24}) + " trailing"}
    assert identity.IdentityBindings().propose(old, old) == ({}, {})
    new = {"content": old["content"].replace("a" * 24, "b" * 24)}
    assert identity.IdentityBindings().propose(old, new) is None


def test_business_object_star_key_is_not_a_message_array_position():
    payload = {"source": {"*": {"role": "user", "id": "msg_aaaaaaaaaaaa"}}, "current_user": "someone"}
    old = {"content": "Select the memory types needed.\nRuntime input (JSON):\n" + json.dumps(payload)}
    new = {"content": old["content"].replace("msg_aaaaaaaaaaaa", "msg_bbbbbbbbbbbb")}
    assert identity.IdentityBindings().propose(old, new) is None


@pytest.mark.parametrize("choices", [None, [None], [{"message": {"tool_calls": [{"function": "bad"}]}}]])
def test_unrecognized_response_shape_preserves_fallback_payload(choices):
    r = record()
    r.response = ProviderResponse(status=200, body={"id": "msg_aaaaaaaaaaaa", "choices": choices})
    got = matcher(r).match(changed(r, "fact 42"), TraceScope())
    assert json.loads(got.response.body_bytes()) == {"id": "msg_bbbbbbbbbbbb", "choices": choices}


@pytest.mark.parametrize("row", ["draft", "drafts", "targets", "items", "existing_indices"])
@pytest.mark.parametrize("field", ["uri", "target_uri"])
@pytest.mark.parametrize("key", ["mbp-" + "d" * 24, "msg_" + "d" * 12,
                                 "20261208_123456_dddddddd", "20261208123456_dddddddd"])
@pytest.mark.parametrize("category", ["entities", "preferences", "patterns", "skills", "tools", "cases"])
def test_runtime_memory_keys_cannot_be_rebound(row, field, key, category):
    old_uri = "ctx://memory-bench-" + "c" * 24 + "/users/mbp-user-" + "a" * 24 + "/memories/" + category + "/" + key
    new_uri = old_uri.replace("c" * 24, "e" * 24).replace("a" * 24, "b" * 24)
    metadata = {field: old_uri}
    payload = {row: metadata if row == "draft" else [metadata]}
    r = record()
    r.request.body["messages"] = [{"role": "user", "content":
        "Decide identity only for these topic memories\n" + json.dumps(payload)}]
    req = r.request.model_copy(deep=True)
    req.body["messages"][0]["content"] = req.body["messages"][0]["content"].replace(old_uri, new_uri)
    wrong = req.model_copy(deep=True)
    wrong.body["messages"][0]["content"] = wrong.body["messages"][0]["content"].replace(key, key.replace("d", "f"))
    m = matcher(r)
    assert m.match(wrong, TraceScope()) is None
    assert m.snapshot().mismatched == 1 and m.snapshot().remaining == 1
    assert m.match(req, TraceScope()) is not None


@pytest.mark.parametrize("category,label,tool_name", [
    ("entities", "Identity catalog: category=entity directory=", "extract_entity"),
    ("entities", "[entity] URI: ", "extract_entity"),
    ("entities", "[Related event] URI: ", "extract_entity"),
    ("entities", "[Recent event] URI: ", "extract_entity"),
    ("preferences", "Identity catalog: category=preference directory=", "extract_preference"),
    ("preferences", "[preference] URI: ", "extract_preference"),
    ("patterns", "Identity catalog: category=pattern directory=", "extract_pattern"),
    ("patterns", "[pattern] URI: ", "extract_pattern"),
    ("skills", "Identity catalog: category=skill directory=", "extract_skill"),
    ("skills", "[skill] URI: ", "extract_skill"),
    ("tools", "Identity catalog: category=tool directory=", "extract_tool"),
    ("tools", "[tool] URI: ", "extract_tool"),
    ("cases", "Identity catalog: category=case directory=", "extract_case"),
    ("cases", "[case] URI: ", "extract_case"),
])
def test_context_and_response_keep_memory_key_equal_to_bound_owner(category, label, tool_name):
    old_id, new_id = "mbp-user-" + "a" * 24, "mbp-user-" + "b" * 24
    prefix = "ctx://memory-bench-" + "c" * 24 + "/users/"
    old_uri = prefix + old_id + "/memories/" + category + "/" + old_id
    new_uri = prefix + new_id + "/memories/" + category + "/" + old_id
    r = record()
    r.request.body["messages"] = [{"role": "user", "content":
        "== Existing Memories (DO NOT re-extract these — update or extend them) ==\n" +
        label + old_uri + "\n==\n"}]
    r.response = ProviderResponse(status=200, body={"choices": [{"message": {"tool_calls": [
        {"function": {"name": tool_name, "arguments": json.dumps({"target_uri": old_uri})}}]}}]})
    req = r.request.model_copy(deep=True)
    req.body["messages"][0]["content"] = req.body["messages"][0]["content"].replace(old_uri, new_uri)
    wrong = req.model_copy(deep=True)
    wrong.body["messages"][0]["content"] = wrong.body["messages"][0]["content"].replace(
        "/" + category + "/" + old_id, "/" + category + "/" + new_id)
    m = reviewed_matcher(r)
    assert m.match(wrong, TraceScope()) is None
    got = m.match(req, TraceScope())
    tool = json.loads(got.response.body_bytes())["choices"][0]["message"]["tool_calls"][0]["function"]
    assert json.loads(tool["arguments"]) == {"target_uri": new_uri}


def test_non_entity_transient_reference_mapping_is_preserved():
    old_uri = "ctx://memory-bench-" + "c" * 24 + "/users/mbp-user-" + "a" * 24 + "/memories/events/20261208123456_dddddddd"
    new_uri = old_uri.replace("a" * 24, "b" * 24).replace("20261208123456_dddddddd", "20261209123456_eeeeeeee")
    r = record()
    r.request.body["messages"] = [{"role": "user", "content":
        'Partition these event drafts by actual occurrence\n' + json.dumps({"draft": {"uri": old_uri}})}]
    r.response = ProviderResponse(status=200, body={"choices": [{"message": {"tool_calls": [
        {"function": {"name": "extract_event", "arguments": json.dumps({"target_uri": old_uri})}}]}}]})
    req = r.request.model_copy(deep=True)
    req.body["messages"][0]["content"] = req.body["messages"][0]["content"].replace(old_uri, new_uri)
    got = matcher(r).match(req, TraceScope())
    tool = json.loads(got.response.body_bytes())["choices"][0]["message"]["tool_calls"][0]["function"]
    assert json.loads(tool["arguments"]) == {"target_uri": new_uri}


@pytest.mark.parametrize("path", ["skills/", "memories/experiences/"])
@pytest.mark.parametrize("key", ["mbp-agent-" + "a" * 24, "msg_" + "d" * 12,
                                 "20261208_123456_dddddddd", "20261208123456_dddddddd"])
def test_actual_agent_memory_paths_preserve_stable_keys(path, key):
    old_actor, new_actor = "mbp-agent-" + "a" * 24, "mbp-agent-" + "b" * 24
    old_uri = "ctx://memory-bench-" + "c" * 24 + "/agents/" + old_actor + "/" + path + key
    new_uri = old_uri.replace("/agents/" + old_actor, "/agents/" + new_actor)
    r = record()
    r.request.body["messages"] = [{"role": "user", "content":
        "Decide identity only for these topic memories\n" + json.dumps({"draft": {"uri": old_uri}})}]
    r.response = ProviderResponse(status=200, body={"choices": [{"message": {"tool_calls": [
        {"function": {"name": "read", "arguments": json.dumps({"uri": old_uri, "content": old_uri})}}]}}]})
    req = r.request.model_copy(deep=True)
    req.body["messages"][0]["content"] = req.body["messages"][0]["content"].replace(old_uri, new_uri)
    wrong = req.model_copy(deep=True)
    wrong.body["messages"][0]["content"] = wrong.body["messages"][0]["content"].replace(
        path + key, path + key.replace("a", "e").replace("d", "f"))
    m = matcher(r)
    assert m.match(wrong, TraceScope()) is None
    assert m.snapshot().remaining == 1
    got = m.match(req, TraceScope())
    tool = json.loads(got.response.body_bytes())["choices"][0]["message"]["tool_calls"][0]["function"]
    assert json.loads(tool["arguments"]) == {"uri": new_uri, "content": old_uri}


@pytest.mark.parametrize("category,owner", [("case", "agent"), ("event", "user")])
@pytest.mark.parametrize("context", [False, True])
@pytest.mark.parametrize("key", ["debug_timeout", "owner", "msg_aaaaaaaaaaaa", "prior_20261208123456_aaaaaaaa"])
def test_append_only_maps_only_generated_suffix(context, key, category, owner):
    old_actor, new_actor = f"mbp-{owner}-" + "a" * 24, f"mbp-{owner}-" + "b" * 24
    if key == "owner":
        key = old_actor
    directory = "ctx://memory-bench-" + "c" * 24 + f"/{owner}s/{old_actor}/memories/{category}s/"
    old_uri = directory + key + "_20261208123456_dddddddd"
    new_uri = directory.replace(old_actor, new_actor) + key + "_20261209123456_eeeeeeee"
    r = record()
    content = ("== Existing Memories (DO NOT re-extract these — update or extend them) ==\n"
               f"[{category}] URI: " + old_uri + "\n==\n" if context else
               "Decide identity only for these topic memories\n" + json.dumps({"draft": {"uri": old_uri}}))
    r.request.body["messages"] = [{"role": "user", "content": content}]
    r.response = ProviderResponse(status=200, body={"choices": [{"message": {"tool_calls": [
        {"function": {"name": "extract_" + category, "arguments": json.dumps({"target_uri": old_uri, "content": old_uri})}}]}}]})
    req = r.request.model_copy(deep=True)
    req.body["messages"][0]["content"] = content.replace(old_uri, new_uri)
    wrong = req.model_copy(deep=True)
    other_key = key.replace("a" * 8, "b" * 8) if "a" * 8 in key else "other"
    wrong.body["messages"][0]["content"] = content.replace(old_uri, new_uri.replace("/" + key + "_", "/" + other_key + "_"))
    m = reviewed_matcher(r) if context else matcher(r)
    assert m.match(wrong, TraceScope()) is None
    assert m.snapshot().remaining == 1
    got = m.match(req, TraceScope())
    assert got is not None
    tool = json.loads(got.response.body_bytes())["choices"][0]["message"]["tool_calls"][0]["function"]
    assert json.loads(tool["arguments"]) == {"target_uri": new_uri, "content": old_uri}


@pytest.mark.parametrize("tool_name,field", [("read", "uri"), ("list", "uri"), ("get_access_stats", "uri"),
                                           ("edit_memory", "target_uri"), ("append_memory", "target_uri")])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("category", ["entities", "preferences", "patterns", "skills", "tools", "cases"])
def test_uri_tools_restore_only_declared_root_reference(tool_name, field, legacy, category):
    r = record()
    old_id, new_id = "mbp-user-" + "a" * 24, "mbp-user-" + "b" * 24
    uri = "ctx://memory-bench-" + "c" * 24 + "/users/" + old_id + "/memories/" + category + "/" + old_id
    restored_uri = uri.replace("/users/" + old_id, "/users/" + new_id)
    arguments = {"uri": uri, "content": uri, "target_uri": uri,
                 "provenance_ids": ["prov:msg_aaaaaaaaaaaa"], "nested": {"uri": uri, "target_uri": uri}}
    function = {"name": tool_name, "arguments": json.dumps(arguments)}
    message = ({"function_call": function} if legacy else {"tool_calls": [{"function": function}]})
    r.response = ProviderResponse(status=200, body={"choices": [{"message": message}]})
    original = r.response.body_bytes()
    got = matcher(r).match(changed(r, "fact 42"), TraceScope())
    message = json.loads(got.response.body_bytes())["choices"][0]["message"]
    tool = message["function_call"] if legacy else message["tool_calls"][0]["function"]
    assert json.loads(tool["arguments"]) == {**arguments, field: restored_uri}
    assert r.response.body_bytes() == original


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
@pytest.mark.parametrize("legacy", [False, True])
def test_multiline_sse_events_restore_split_arguments_and_preserve_other_fields(newline, legacy):
    r = record()
    old_id, new_id = "mbp-user-" + "a" * 24, "mbp-user-" + "b" * 24
    uri = "ctx://memory-bench-" + "c" * 24 + "/users/" + old_id + "/memories/entities/" + old_id
    arguments = {"target_uri": uri, "provenance_ids": ["prov:1:archive:source:msg_aaaaaaaaaaaa", "prov:msg_aaaaaaaaaaaa"], "content": old_id}
    encoded = json.dumps(arguments)
    cut = encoded.index(old_id) + 12
    frames = []
    for i, part in enumerate([encoded[:cut], encoded[cut:]]):
        function = {"name": "extract_" if i == 0 else "entity", "arguments": part}
        delta = {"content": old_id, "reasoning_content": old_id}
        if legacy:
            delta["function_call"] = function
        else:
            delta["tool_calls"] = [{"index": 0, "function": function}]
        payload = {"id": "msg_aaaaaaaaaaaa", "choices": [{"index": 0, "delta": delta}]}
        raw = newline.join([b": keep comment", b"event: message", b"id: recorded-event",
            *[b"data: " + line for line in json.dumps(payload, indent=2).encode().splitlines()], b"", b""])
        frames.append(TraceStreamFrame(ordinal=i + 1, raw_base64=base64.b64encode(raw).decode()))
    tail = newline.join([b"data: {", b"data: invalid JSON", b"", b"data: [DONE]", b"", b""])
    frames.append(TraceStreamFrame(ordinal=3, raw_base64=base64.b64encode(tail).decode()))
    original = b"".join(f.body_bytes() for f in frames)
    r.response = ProviderResponse(status=200, headers={"content-type": "text/event-stream"},
        raw_body_base64=base64.b64encode(original).decode(), stream_frames=frames)
    got = matcher(r).match(changed(r, "fact 42"), TraceScope()).response
    restored_arguments = ""
    assert [f.ordinal for f in got.stream_frames] == [1, 2, 3]
    for frame in got.stream_frames[:2]:
        raw = frame.body_bytes()
        assert raw.startswith(newline.join([b": keep comment", b"event: message", b"id: recorded-event", b""]))
        assert raw.endswith(newline * 2)
        payload = json.loads(b"\n".join(line[5:].lstrip() for line in raw.splitlines() if line.startswith(b"data:")))
        assert payload["id"] == "msg_bbbbbbbbbbbb"
        delta = payload["choices"][0]["delta"]
        assert delta["content"] == delta["reasoning_content"] == old_id
        tool = delta["function_call"] if legacy else delta["tool_calls"][0]["function"]
        restored_arguments += tool["arguments"]
    assert json.loads(restored_arguments) == {**arguments,
        "target_uri": uri.replace("/users/" + old_id, "/users/" + new_id),
        "provenance_ids": ["prov:1:archive:source:msg_bbbbbbbbbbbb", "prov:msg_aaaaaaaaaaaa"]}
    assert got.stream_frames[-1].body_bytes() == tail
    assert got.body_bytes() == b"".join(f.body_bytes() for f in got.stream_frames)
    assert r.response.body_bytes() == original


def reviewed_record():
    r = record()
    header = "== Existing Memories (DO NOT re-extract these — update or extend them) =="
    prefix = "[Related event] URI: ctx://memory-bench-" + "a"*24 + "/users/mbp-user-" + "a"*24
    line = prefix + "/memories/events/route_20260101000000_12345678"
    r.request.body["messages"] = [{"role": "user", "content": "\n".join(
        [header, line, "Content: business example", line, line])}]
    r.matching = TraceMatching(mode="strict", key_version=r.protocol + "/1", key="test",
                               metadata_lines=(1, 4))
    return r


def test_reviewed_lines_bind_only_declared_legacy_metadata():
    r = reviewed_record()
    m = ReplayMatcher(records=[r], match_mode="strict", copies=1, identity_policy="ogmemory-ids/2")
    request = r.request.model_copy(deep=True)
    lines = request.body["messages"][0]["content"].splitlines()
    for i in (1, 4):
        lines[i] = lines[i].replace("a"*24, "b"*24).replace("12345678", "12345679")
    for i, value in [(3, lines[4]), (4, lines[4].replace("route", "different")),
                     (4, lines[4].replace("12345679", "12345680"))]:
        changed_lines = lines.copy()
        changed_lines[i] = value
        request.body["messages"][0]["content"] = "\n".join(changed_lines)
        assert m.match(request, TraceScope()) is None
    request.body["messages"][0]["content"] = "\n".join(lines)
    assert m.match(request, TraceScope()) is not None
    assert m.snapshot().matched == 1


@pytest.mark.parametrize("lines", [(0,), (2,), (1, 1), (1, 88)])
def test_unreviewable_layout_rejected(lines):
    r = reviewed_record()
    r.matching.metadata_lines = lines
    with pytest.raises(ValueError, match="metadata_lines"):
        ReplayMatcher(records=[r], match_mode="strict", copies=1, identity_policy="ogmemory-ids/2")


def test_layout_does_not_apply_to_other_policies_or_conflicting_records():
    r = reviewed_record()
    with pytest.raises(ValueError, match="metadata_lines"):
        matcher(r)
    conflicting = r.model_copy(deep=True)
    conflicting.matching.metadata_lines = (1, 3, 4)
    with pytest.raises(ValueError, match="conflicting_metadata_lines"):
        ReplayMatcher(records=[r, conflicting], match_mode="strict", copies=1,
                      identity_policy="ogmemory-ids/2")
