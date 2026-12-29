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


_OLD_USER, _NEW_USER = "mbp-user-" + "a" * 24, "mbp-user-" + "b" * 24
_OLD_AGENT, _NEW_AGENT = "mbp-agent-" + "a" * 24, "mbp-agent-" + "b" * 24
_OLD_ACCT, _NEW_ACCT = "mbp-account-" + "a" * 24, "mbp-account-" + "b" * 24
_OLD_MSG, _NEW_MSG = "msg_" + "a" * 12, "msg_" + "b" * 12
_CTX_PREFIX = "ctx://memory-bench-" + "c" * 24
_EXISTING_HEADER = "== Existing Memories (DO NOT re-extract these — update or extend them) ==\n"
_SELECT_PROMPT = "Select the memory types needed.\nRuntime input (JSON):\n"


def _prompt_record(content, *, metadata_message=0, metadata_lines=(), response=None):
    rec = record()
    rec.request.body["messages"] = [{"role": "user", "content": content}]
    rec.matching = None if metadata_message is None and not metadata_lines else TraceMatching(
        mode="strict", key_version=rec.protocol + "/1", key="test",
        metadata_message=metadata_message, metadata_lines=metadata_lines)
    return rec.model_copy(update={"response": response}) if response is not None else rec


def _replace_content(rec, old, new):
    req = rec.request.model_copy(deep=True)
    req.body["messages"][0]["content"] = req.body["messages"][0]["content"].replace(old, new)
    return req


def _tool_response(name, arguments, *, legacy=False, content=None, response_id=None):
    fn = {"name": name, "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments)}
    if legacy:
        msg = {"function_call": fn}
    else:
        tool = {"function": fn}
        if response_id:
            tool["id"] = response_id
        msg = {"tool_calls": [tool]}
    if content is not None:
        msg["content"] = content
    body = {"choices": [{"message": msg}]}
    if response_id:
        body["id"] = response_id
    return ProviderResponse(status=200, body=body)


def _tool_arguments(response, *, legacy=False):
    msg = json.loads(response.body_bytes())["choices"][0]["message"]
    return json.loads((msg["function_call"] if legacy else msg["tool_calls"][0]["function"])["arguments"])


def _v2_matcher(*records):
    return ReplayMatcher(records=list(records), match_mode="strict", copies=1, identity_policy="ogmemory-ids/2")


def _reject_then_match(m, wrong, good):
    assert m.match(wrong, TraceScope()) is None
    assert m.snapshot().mismatched == 1 and m.snapshot().remaining == 1
    got = m.match(good, TraceScope())
    assert got is not None
    return got


@pytest.mark.parametrize("original,changed_input", [
    ([1, 2], [True, 2]), ([1, 2], [1.0, 2]), ([1, 0], [1, False]), ([[1, 2]], [[True, 2]]),
])
def test_embedding_identity_uses_strict_json_types(original, changed_input):
    rec = _embedding_record(1)
    rec.request.body["input"] = original
    req = rec.request.model_copy(deep=True)
    req.body["input"] = changed_input
    assert _reject_then_match(matcher(rec), req, rec.request) == rec


def test_business_url_and_actor_kind_are_not_transient():
    url_old, url_new = "https://example.com/doc_20261208123456_aaaaaaaa", "https://example.com/doc_20261209123456_bbbbbbbb"
    rec = _prompt_record(_SELECT_PROMPT + json.dumps({"current_user": _OLD_USER, "draft": {"uri": url_old}}))
    _reject_then_match(matcher(rec), _replace_content(rec, url_old, url_new), _replace_content(rec, _OLD_USER, _NEW_USER))
    actor_rec = record()
    _reject_then_match(matcher(actor_rec), _replace_content(actor_rec, _OLD_USER, _NEW_AGENT), changed(actor_rec, "fact 42"))
    top_rec = _prompt_record("fact 42", metadata_message=None)
    top_rec.request.body["messages"][0]["id"] = _OLD_USER
    wrong_kind, good_kind = top_rec.request.model_copy(deep=True), top_rec.request.model_copy(deep=True)
    wrong_kind.body["messages"][0]["id"], good_kind.body["messages"][0]["id"] = _NEW_AGENT, _NEW_USER
    _reject_then_match(matcher(top_rec), wrong_kind, good_kind)


@pytest.mark.parametrize("embedded", [False, True])
def test_metadata_id_shared_with_business_content_stays_strict(embedded):
    if embedded:
        rec = _prompt_record(_SELECT_PROMPT + json.dumps({"messages": [{"id": _OLD_MSG, "role": "user", "content": f"hint {_OLD_MSG}"}]}))
        both = _replace_content(rec, _OLD_MSG, _NEW_MSG)
        id_only = _replace_content(rec, f'"id": "{_OLD_MSG}"', f'"id": "{_NEW_MSG}"')
    else:
        rec = _prompt_record(f"hint {_OLD_MSG}", metadata_message=None)
        rec.request.body["messages"][0]["id"] = _OLD_MSG
        both, id_only = rec.request.model_copy(deep=True), rec.request.model_copy(deep=True)
        both.body["messages"][0] = {"id": _NEW_MSG, "role": "user", "content": f"hint {_NEW_MSG}"}
        id_only.body["messages"][0]["id"] = _NEW_MSG
    got = _reject_then_match(matcher(rec), both, id_only)
    assert json.loads(got.response.body_bytes()) == {"id": _NEW_MSG}


@pytest.mark.parametrize("source,old_tok,new_tok", [
    (f"fact {_OLD_MSG}", _OLD_MSG, _NEW_MSG),
    (f'Runtime input (JSON):\n{{"account_id":"{_OLD_ACCT}"}}', _OLD_ACCT, _NEW_ACCT),
    (f'{{"account_id":"{_OLD_ACCT}"}}', _OLD_ACCT, _NEW_ACCT),
    ({"account_id": _OLD_ACCT}, _OLD_ACCT, _NEW_ACCT),
    ({"wrapper": {"account_id": _OLD_ACCT}}, _OLD_ACCT, _NEW_ACCT),
])
def test_nested_source_business_cannot_rebind_while_known_metadata_maps(source, old_tok, new_tok):
    payload = {"current_user": _OLD_USER, "source": source, "catalog": []}
    rec = _prompt_record(_SELECT_PROMPT + json.dumps(payload), response=ProviderResponse(status=200, body={"id": _OLD_USER}))
    got = _reject_then_match(matcher(rec), _replace_content(rec, old_tok, new_tok), _replace_content(rec, _OLD_USER, _NEW_USER))
    assert json.loads(got.response.body_bytes()) == {"id": _NEW_USER}


def test_invalid_runtime_json_does_not_establish_identity_bindings():
    base = _SELECT_PROMPT + json.dumps({"current_user": _OLD_USER})
    r_invalid = _prompt_record(base + " trailing")
    r_valid = _prompt_record(base, response=ProviderResponse(status=200, body={"id": _OLD_USER}))
    r_valid.request.body["temperature"] = 0.2
    m = matcher(r_invalid, r_valid)
    assert m.match(_replace_content(r_invalid, _OLD_USER, _NEW_USER), TraceScope()) is None
    assert m.snapshot().mismatched == 1 and m.snapshot().remaining == 2
    assert m.match(r_invalid.request, TraceScope()) == r_invalid
    got = m.match(_replace_content(r_valid, _OLD_USER, _NEW_USER), TraceScope())
    assert got is not None and json.loads(got.response.body_bytes()) == {"id": _NEW_USER}


def test_business_object_star_key_is_not_a_message_array_position():
    star_rec = _prompt_record(_SELECT_PROMPT + json.dumps({"source": {"*": {"role": "user", "id": _OLD_MSG}}, "current_user": _OLD_USER}))
    _reject_then_match(matcher(star_rec), _replace_content(star_rec, _OLD_MSG, _NEW_MSG), _replace_content(star_rec, _OLD_USER, _NEW_USER))
    list_rec = _prompt_record(_SELECT_PROMPT + json.dumps({"source": [{"role": "user", "id": _OLD_MSG}]}))
    got = matcher(list_rec).match(_replace_content(list_rec, _OLD_MSG, _NEW_MSG), TraceScope())
    assert got is not None and json.loads(got.response.body_bytes()) == {"id": _NEW_MSG}


@pytest.mark.parametrize("role", ["tool", "function", "assistant", "system"])
def test_non_user_metadata_message_is_rejected(role):
    rec = _prompt_record(_SELECT_PROMPT + json.dumps({"current_user": _OLD_USER}))
    rec.request.body["messages"][0]["role"] = role
    with pytest.raises(ValueError, match="invalid_metadata_message"):
        matcher(rec)


def test_bare_business_json_is_not_a_runtime_template():
    raw_json = json.dumps({"current_user": _OLD_USER})
    bare = _prompt_record(raw_json)
    assert _reject_then_match(matcher(bare), _replace_content(bare, _OLD_USER, _NEW_USER), bare.request) == bare
    prefixed = _prompt_record(_SELECT_PROMPT + raw_json)
    assert matcher(prefixed).match(_replace_content(prefixed, _OLD_USER, _NEW_USER), TraceScope()) is not None


def test_extraction_identity_anchor_preserves_business_occurrences():
    header = (_EXISTING_HEADER + "== IDENTITY ANCHOR ==\n"
              f"The user (the human you serve) is identified as '{_OLD_USER}'.\n"
              f"  - Their name in a [Name]: prefix if it matches '{_OLD_USER}'\n"
              f"  - Any alias or nickname that resolves to '{_OLD_USER}'\n==\n")
    rec = _prompt_record(header + "Business fact: " + _OLD_USER, metadata_lines=(2, 3, 4))
    _reject_then_match(_v2_matcher(rec), _replace_content(rec, _OLD_USER, _NEW_USER),
                       _replace_content(rec, header, header.replace(_OLD_USER, _NEW_USER)))


def test_response_restoration_preserves_model_business_content():
    rec = record()
    content = f'My hint is {_OLD_MSG}; {{"account_id":"{_OLD_USER}"}}'
    rec.response = ProviderResponse(status=200, body={"id": _OLD_MSG, "choices": [{"message": {"role": "assistant", "content": content}}]})
    body = json.loads(matcher(rec).match(changed(rec, "fact 42"), TraceScope()).response.body_bytes())
    assert body["id"] == _NEW_MSG and body["choices"][0]["message"]["content"] == content


@pytest.mark.parametrize("tool_name", ["extract_entity", "unrecognized_business_tool"])
@pytest.mark.parametrize("legacy", [False, True])
def test_response_only_restores_known_tool_metadata(tool_name, legacy):
    rec, uri = record(), f"{_CTX_PREFIX}/users/{_OLD_USER}/memories/entities/x"
    arguments = {"target_uri": uri, "account_id": _OLD_USER, "content": _OLD_USER, "nested_business": {"account_id": _OLD_USER}}
    rec.response = _tool_response(tool_name, arguments, legacy=legacy, response_id=_OLD_MSG)
    got = matcher(rec).match(changed(rec, "fact 42"), TraceScope()).response
    body = json.loads(got.body_bytes())
    assert body["id"] == _NEW_MSG
    if not legacy:
        assert body["choices"][0]["message"]["tool_calls"][0]["id"] == _NEW_MSG
    expected_uri = uri.replace(_OLD_USER, _NEW_USER) if tool_name == "extract_entity" else uri
    assert _tool_arguments(got, legacy=legacy) == {**arguments, "target_uri": expected_uri}


_MALFORMED_URI = f"{_CTX_PREFIX}/users/{_OLD_USER}/memories/entities/x"
_VALID_ARGS = json.dumps({"target_uri": _MALFORMED_URI})


@pytest.mark.parametrize("raw_args", [
    pytest.param('{"target_uri":"' + _MALFORMED_URI, id="truncated"), pytest.param(_VALID_ARGS + " trailing", id="trailing"),
    pytest.param("\u00a0" + _VALID_ARGS, id="leading-nbsp"), pytest.param(_VALID_ARGS + "\u00a0", id="trailing-nbsp"),
])
def test_malformed_tool_arguments_keep_original_fallback_text(raw_args):
    rec, valid_rec = record(), record()
    rec.response = _tool_response("extract_entity", raw_args, response_id=_OLD_MSG)
    body = json.loads(matcher(rec).match(changed(rec, "fact 42"), TraceScope()).response.body_bytes())
    assert body["id"] == _NEW_MSG and body["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] == raw_args
    valid_rec.response = _tool_response("extract_entity", _VALID_ARGS, response_id=_OLD_MSG)
    got = matcher(valid_rec).match(changed(valid_rec, "fact 42"), TraceScope()).response
    assert _tool_arguments(got) == {"target_uri": _MALFORMED_URI.replace(_OLD_USER, _NEW_USER)}


@pytest.mark.parametrize("choices", [None, [None], [{"message": {"tool_calls": [{"function": "bad"}]}}]])
def test_unrecognized_response_shape_preserves_fallback_payload(choices):
    rec = record()
    rec.response = ProviderResponse(status=200, body={"id": _OLD_MSG, "choices": choices})
    assert json.loads(matcher(rec).match(changed(rec, "fact 42"), TraceScope()).response.body_bytes()) == {"id": _NEW_MSG, "choices": choices}


@pytest.mark.parametrize("row,field,category,key", [
    ("draft", "uri", "entities", "mbp-" + "d" * 24), ("drafts", "target_uri", "preferences", "msg_" + "d" * 12),
    ("targets", "uri", "patterns", "20261208_123456_dddddddd"), ("items", "target_uri", "skills", "20261208123456_dddddddd"),
    ("existing_indices", "uri", "tools", "mbp-" + "d" * 24), ("draft", "target_uri", "cases", "msg_" + "d" * 12),
    ("drafts", "uri", "cases", "20261208_123456_dddddddd"), ("targets", "target_uri", "entities", "20261208123456_dddddddd"),
    ("items", "uri", "preferences", "mbp-" + "d" * 24), ("existing_indices", "target_uri", "skills", "msg_" + "d" * 12),
])
def test_runtime_memory_keys_cannot_be_rebound(row, field, category, key):
    old_uri = f"{_CTX_PREFIX}/users/{_OLD_USER}/memories/{category}/{key}"
    new_uri = old_uri.replace("c" * 24, "e" * 24).replace("a" * 24, "b" * 24)
    payload = {row: {field: old_uri} if row == "draft" else [{field: old_uri}]}
    rec = _prompt_record("Decide identity only for these topic memories\n" + json.dumps(payload))
    req = _replace_content(rec, old_uri, new_uri)
    wrong = _replace_content(rec, old_uri, new_uri.replace(key, key.replace("d", "f")))
    _reject_then_match(matcher(rec), wrong, req)


_CATEGORY_PARAMS = [
    (cat, label, f"extract_{singular}")
    for cat, singular in (("entities", "entity"), ("preferences", "preference"), ("patterns", "pattern"),
                          ("skills", "skill"), ("tools", "tool"), ("cases", "case"))
    for label in (f"Identity catalog: category={singular} directory=", f"[{singular}] URI: ")
] + [("entities", "[Related event] URI: ", "extract_entity"), ("entities", "[Recent event] URI: ", "extract_entity")]


@pytest.mark.parametrize("category,label,tool_name", _CATEGORY_PARAMS)
def test_context_and_response_keep_memory_key_equal_to_bound_owner(category, label, tool_name):
    old_uri = f"{_CTX_PREFIX}/users/{_OLD_USER}/memories/{category}/{_OLD_USER}"
    new_uri = f"ctx://memory-bench-{'e' * 24}/users/{_NEW_USER}/memories/{category}/{_OLD_USER}"
    header = f"{_EXISTING_HEADER}{label}{old_uri}\n==\n"
    rec = _prompt_record(header + "Business URI: " + old_uri, metadata_lines=(1,),
                         response=_tool_response(tool_name, {"target_uri": old_uri, "content": old_uri, "nested": {"target_uri": old_uri}}, content=old_uri))
    wrong_key = _replace_content(rec, header, header.replace(old_uri, new_uri.replace(f"/{category}/{_OLD_USER}", f"/{category}/{_NEW_USER}")))
    m = _v2_matcher(rec)
    assert m.match(wrong_key, TraceScope()) is None and m.match(_replace_content(rec, old_uri, new_uri), TraceScope()) is None
    assert m.snapshot().mismatched == 2 and m.snapshot().remaining == 1
    got = m.match(_replace_content(rec, header, header.replace(old_uri, new_uri)), TraceScope()).response
    assert json.loads(got.body_bytes())["choices"][0]["message"]["content"] == old_uri
    assert _tool_arguments(got) == {"target_uri": new_uri, "content": old_uri, "nested": {"target_uri": old_uri}}


def test_non_entity_transient_reference_mapping_is_preserved():
    old_uri = f"{_CTX_PREFIX}/users/{_OLD_USER}/memories/events/20261208123456_dddddddd"
    new_uri = old_uri.replace("a" * 24, "b" * 24).replace("20261208123456_dddddddd", "20261209123456_eeeeeeee")
    rec = _prompt_record("Partition these event drafts by actual occurrence\n" + json.dumps({"draft": {"uri": old_uri}}),
                         response=_tool_response("extract_event", {"target_uri": old_uri}))
    assert _tool_arguments(matcher(rec).match(_replace_content(rec, old_uri, new_uri), TraceScope()).response) == {"target_uri": new_uri}


@pytest.mark.parametrize("path", ["skills/", "memories/experiences/"])
@pytest.mark.parametrize("key", [_OLD_AGENT, "msg_" + "d" * 12, "20261208_123456_dddddddd", "20261208123456_dddddddd"])
def test_actual_agent_memory_paths_preserve_stable_keys(path, key):
    old_uri = f"{_CTX_PREFIX}/agents/{_OLD_AGENT}/{path}{key}"
    new_uri = old_uri.replace(f"/agents/{_OLD_AGENT}", f"/agents/{_NEW_AGENT}")
    rec = _prompt_record("Decide identity only for these topic memories\n" + json.dumps({"draft": {"uri": old_uri}}),
                         response=_tool_response("read", {"uri": old_uri, "content": old_uri}))
    wrong = _replace_content(rec, old_uri, new_uri.replace(path + key, path + key.replace("a" * 24, "b" * 24).replace("d", "f")))
    got = _reject_then_match(matcher(rec), wrong, _replace_content(rec, old_uri, new_uri))
    assert _tool_arguments(got.response) == {"uri": new_uri, "content": old_uri}


_APPEND_ONLY_CASES = [
    (cat, owner, key, other)
    for cat, owner, actor_old, actor_new in (("case", "agent", _OLD_AGENT, _NEW_AGENT), ("event", "user", _OLD_USER, _NEW_USER))
    for key, other in (("debug_timeout", "other"), (actor_old, actor_new), (_OLD_MSG, _NEW_MSG),
                       ("prior_20261208123456_aaaaaaaa", "prior_20261208123456_bbbbbbbb"))
]


@pytest.mark.parametrize("context", [False, True])
@pytest.mark.parametrize("category,owner,key,other_key", _APPEND_ONLY_CASES)
def test_append_only_maps_only_generated_suffix(context, category, owner, key, other_key):
    old_actor, new_actor = f"mbp-{owner}-" + "a" * 24, f"mbp-{owner}-" + "b" * 24
    directory = f"{_CTX_PREFIX}/{owner}s/{old_actor}/memories/{category}s/"
    old_uri = f"{directory}{key}_20261208123456_dddddddd"
    new_uri = f"{directory.replace(old_actor, new_actor)}{key}_20261209123456_eeeeeeee"
    response = _tool_response(f"extract_{category}", {"target_uri": old_uri, "content": old_uri})
    if context:
        rec = _prompt_record(f"{_EXISTING_HEADER}[{category}] URI: {old_uri}\n==\n", metadata_lines=(1,), response=response)
        m = _v2_matcher(rec)
    else:
        rec = _prompt_record("Decide identity only for these topic memories\n" + json.dumps({"draft": {"uri": old_uri}}), response=response)
        m = matcher(rec)
    wrong = _replace_content(rec, old_uri, new_uri.replace(f"/{key}_", f"/{other_key}_"))
    got = _reject_then_match(m, wrong, _replace_content(rec, old_uri, new_uri))
    assert _tool_arguments(got.response) == {"target_uri": new_uri, "content": old_uri}


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("tool_name,field,category", [
    ("read", "uri", "entities"), ("list", "uri", "preferences"), ("get_access_stats", "uri", "patterns"),
    ("edit_memory", "target_uri", "skills"), ("append_memory", "target_uri", "tools"), ("read", "uri", "cases"),
])
def test_uri_tools_restore_only_declared_root_reference(tool_name, field, legacy, category):
    rec = record()
    uri = f"{_CTX_PREFIX}/users/{_OLD_USER}/memories/{category}/{_OLD_USER}"
    arguments = {"uri": uri, "content": uri, "target_uri": uri, "provenance_ids": [f"prov:1:archive:source:{_OLD_MSG}"], "nested": {"uri": uri, "target_uri": uri}}
    rec.response = _tool_response(tool_name, arguments, legacy=legacy)
    original = rec.response.body_bytes()
    got = matcher(rec).match(changed(rec, "fact 42"), TraceScope()).response
    assert _tool_arguments(got, legacy=legacy) == {**arguments, field: uri.replace(f"/users/{_OLD_USER}", f"/users/{_NEW_USER}")}
    assert rec.response.body_bytes() == original


@pytest.mark.parametrize("tool_name,split_name,legacy,newline", [
    ("extract_entity", True, False, b"\n"), ("extract_entity", True, True, b"\r\n"), ("extract_entity", False, False, b"\r\n"),
    ("edit_memory", True, False, b"\n"), ("append_memory", False, True, b"\n"),
])
def test_multiline_sse_events_restore_split_arguments_and_preserve_other_fields(tool_name, split_name, legacy, newline):
    rec, uri = record(), f"{_CTX_PREFIX}/users/{_OLD_USER}/memories/entities/{_OLD_USER}"
    arguments = {"target_uri": uri, "provenance_ids": [f"prov:1:archive:source:{_OLD_MSG}", f"prov:{_OLD_MSG}"], "content": _OLD_USER}
    encoded, head_name, tail_name = json.dumps(arguments), *tool_name.split("_", 1)
    cut = encoded.index(_OLD_USER) + 12
    name_parts = (head_name + "_", tail_name) if split_name else (tool_name, None)
    sse_head = [b": keep comment", b"event: message", b"id: recorded-event"]
    raw_frames = []
    for name, part in zip(name_parts, (encoded[:cut], encoded[cut:])):
        fn = {"arguments": part} if name is None else {"name": name, "arguments": part}
        call_field = {"function_call": fn} if legacy else {"tool_calls": [{"index": 0, "function": fn}]}
        payload = {"id": _OLD_MSG, "choices": [{"index": 0, "delta": {"content": _OLD_USER, "reasoning_content": _OLD_USER, **call_field}}]}
        raw_frames.append(newline.join([*sse_head, *[b"data: " + line for line in json.dumps(payload, indent=2).encode().splitlines()], b"", b""]))
    tail = newline.join([b"data: {", b"data: invalid JSON", b"", b"data: [DONE]", b"", b""])
    frames = [TraceStreamFrame(ordinal=i, raw_base64=base64.b64encode(raw).decode("ascii")) for i, raw in enumerate([*raw_frames, tail], 1)]
    rec.response = ProviderResponse.from_stream_frames(status=200, headers={"content-type": "text/event-stream"}, frames=frames)
    original, got = rec.response.body_bytes(), matcher(rec).match(changed(rec, "fact 42"), TraceScope()).response
    assert [f.ordinal for f in got.stream_frames] == [1, 2, 3]
    restored_args = ""
    for frame in got.stream_frames[:2]:
        raw = frame.body_bytes()
        assert raw.startswith(newline.join([*sse_head, b""])) and raw.endswith(newline * 2)
        payload = json.loads(b"\n".join(line[5:].lstrip() for line in raw.splitlines() if line.startswith(b"data:")))
        delta = payload["choices"][0]["delta"]
        assert payload["id"] == _NEW_MSG and delta["content"] == delta["reasoning_content"] == _OLD_USER
        restored_args += (delta["function_call"] if legacy else delta["tool_calls"][0]["function"])["arguments"]
    expected_prov = [f"prov:1:archive:source:{_NEW_MSG}", f"prov:{_OLD_MSG}"] if tool_name == "extract_entity" else arguments["provenance_ids"]
    assert json.loads(restored_args) == {**arguments, "target_uri": uri.replace(f"/users/{_OLD_USER}", f"/users/{_NEW_USER}"), "provenance_ids": expected_prov}
    assert got.stream_frames[-1].body_bytes() == tail and got.body_bytes() == b"".join(f.body_bytes() for f in got.stream_frames)
    assert rec.response.body_bytes() == original


def _reviewed_record():
    line = f"[Related event] URI: ctx://memory-bench-{'a' * 24}/users/{_OLD_USER}/memories/events/route_20260101000000_12345678"
    return _prompt_record(_EXISTING_HEADER + "\n".join([line, "Content: business example", line, line]), metadata_lines=(1, 4))


def test_reviewed_lines_bind_only_declared_legacy_metadata():
    rec = _reviewed_record()
    m, request = _v2_matcher(rec), rec.request.model_copy(deep=True)
    lines = request.body["messages"][0]["content"].splitlines()
    for i in (1, 4):
        lines[i] = lines[i].replace("a" * 24, "b" * 24).replace("12345678", "12345679")
    for i, value in [(3, lines[4]), (4, lines[4].replace("route", "different")), (4, lines[4].replace("12345679", "12345680"))]:
        request.body["messages"][0]["content"] = "\n".join([*lines[:i], value, *lines[i + 1:]])
        assert m.match(request, TraceScope()) is None
    request.body["messages"][0]["content"] = "\n".join(lines)
    assert m.match(request, TraceScope()) is not None and m.snapshot().matched == 1


@pytest.mark.parametrize("lines", [(0,), (2,), (1, 1), (1, 88)])
def test_unreviewable_layout_rejected(lines):
    rec = _reviewed_record()
    rec.matching.metadata_lines = lines
    with pytest.raises(ValueError, match="metadata_lines"):
        _v2_matcher(rec)


def test_layout_does_not_apply_to_other_policies_or_conflicting_records():
    rec = _reviewed_record()
    with pytest.raises(ValueError, match="metadata_lines"):
        matcher(rec)
    conflicting = rec.model_copy(deep=True)
    conflicting.matching.metadata_lines = (1, 3, 4)
    with pytest.raises(ValueError, match="conflicting_metadata_lines"):
        _v2_matcher(rec, conflicting)
