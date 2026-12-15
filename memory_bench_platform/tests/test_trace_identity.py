import json
import pytest
from test_trace_matching import _embedding_record
from memory_bench_platform.trace_runtime.protocol import ProviderRequest, ProviderResponse, TraceMatching, TraceScope
from memory_bench_platform.trace_runtime.matching import ReplayMatcher


def record():
    body = {"model": "deepseek-flash", "temperature": .7, "messages": [{
        "role": "user", "content": "Select the memory types needed.\nRuntime input (JSON):\n" + json.dumps({"current_user": "mbp-user-"+"a"*24,
            "messages": [{"role": "user", "content": "fact 42", "id": "msg_"+"a"*12}]})}]}
    return _embedding_record(1).model_copy(update={
        "matching": TraceMatching(mode="strict", key_version="openai-chat-completions/1", key="test", metadata_message=0),
        "channel": "llm", "protocol": "openai-chat-completions",
        "request": ProviderRequest(method="POST", path="/v1/chat/completions", body=body),
        "response": ProviderResponse(status=200, body={"id": "msg_"+"a"*12})})


def changed(r, text):
    req=r.request.model_copy(deep=True)
    req.body=json.loads(json.dumps(req.body).replace("mbp-user-"+"a"*24,"mbp-user-"+"b"*24).replace("msg_"+"a"*12,"msg_"+"b"*12).replace("fact 42",text))
    return req


def matcher(r):
    return ReplayMatcher(records=[r], match_mode="strict", copies=1, identity_policy="ogmemory-ids/1")


def identity_pair():
    a = record()
    b = a.model_copy(deep=True)
    b.request.body = json.loads(json.dumps(a.request.body).replace("a" * 24, "d" * 24).replace("a" * 12, "d" * 12))
    a.response = ProviderResponse(status=200, body={"answer": "A"})
    b.response = ProviderResponse(status=200, body={"answer": "B"})
    return a, b


def test_identity_exact_candidates_keep_their_own_responses():
    a, b = identity_pair()
    m = ReplayMatcher(records=[a, b], match_mode="strict", copies=1, identity_policy="ogmemory-ids/1")
    assert m.match(b.request, TraceScope()).response.body_bytes() == b.response.body_bytes()
    assert m.match(a.request, TraceScope()).response.body_bytes() == a.response.body_bytes()
    assert m.snapshot().matched == 2 and m.snapshot().mismatched == 0


def test_identity_ambiguous_candidates_are_not_consumed_or_bound():
    a, b = identity_pair()
    m = ReplayMatcher(records=[a, b], match_mode="strict", copies=1, identity_policy="ogmemory-ids/1")
    assert m.match(changed(a, "fact 42"), TraceScope()) is None
    assert m.snapshot().remaining == 2 and m.snapshot().mismatched == 1
    assert m.match(b.request, TraceScope()).response.body_bytes() == b.response.body_bytes()
    assert m.match(changed(a, "fact 42"), TraceScope()).response.body_bytes() == a.response.body_bytes()


@pytest.mark.parametrize("count", [8, 32])
def test_identity_normalization_work_is_linear_in_distinct_requests(monkeypatch, count):
    from memory_bench_platform.trace_runtime import identity
    calls = []
    original = identity._shape
    def shape(body, layout=None):
        calls.append(True)
        return original(body, layout)
    monkeypatch.setattr(identity, "_shape", shape)
    records = []
    for index in range(count):
        r = record()
        r.request.body["temperature"] = index / count
        records.append(r)
    m = ReplayMatcher(records=records, match_mode="strict", copies=2, identity_policy="ogmemory-ids/1")
    for r in reversed(records):
        for _ in range(2):
            assert m.match(changed(r, "fact 42"), TraceScope()) is not None
    assert len(calls) <= 3 * count
    assert m.snapshot().matched == 2 * count and m.snapshot().remaining == 0


def test_identity_proposals_extend_bindings_without_copying_history():
    from collections import UserDict
    from memory_bench_platform.trace_runtime.identity import IdentityBindings
    class LookupOnly(UserDict):
        def __iter__(self):
            raise AssertionError("proposal traversed all historical bindings")
    def request(char):
        return {"messages": [{"role": "user", "id": "msg_" + char * 12, "content": "same"}]}
    bindings = IdentityBindings()
    bindings.commit(bindings.propose(request("a"), request("b")))
    bindings.forward, bindings.reverse = LookupOnly(bindings.forward), LookupOnly(bindings.reverse)
    assert bindings.propose(request("a"), request("c")) is None
    assert bindings.propose(request("a"), request("b")) == ({}, {})
    bindings.commit(bindings.propose(request("c"), request("d")))
    assert bindings.forward["msg_" + "b" * 12] == "msg_" + "a" * 12
    assert bindings.reverse["msg_" + "c" * 12] == "msg_" + "d" * 12


@pytest.mark.parametrize("kind", ["archive", "memory"])
def test_encoded_provenance_matches_and_restores_all_ids(kind):
    from urllib.parse import quote
    from memory_bench_platform.trace_runtime.identity import IdentityBindings
    archive, current = "20261208_123456_aaaaaaaa", "20261209_123456_bbbbbbbb"
    old_user, new_user = "mbp-user-" + "a" * 24, "mbp-user-" + "b" * 24
    old_uri = "ctx://memory-bench-" + "c" * 24 + "/users/" + old_user + "/memories/entities/" + old_user
    new_uri = old_uri.replace("/users/" + old_user, "/users/" + new_user)
    def prov(source, ids):
        return "prov:1:" + kind + ":" + quote(source, safe="") + ":" + quote(ids, safe="")
    before = prov(archive, "msg_" + "a" * 12 + ",msg_" + "b" * 12) if kind == "archive" else prov(old_uri, "field:detail")
    after = prov(current, "msg_" + "c" * 12 + ",msg_" + "d" * 12) if kind == "archive" else prov(new_uri, "field:detail")
    def request(user, archive_id, ids, ref):
        return {"messages": [{"role": "user", "content": "Decide identity only for these topic memories\n" + json.dumps({
            "current_user": user, "archive_id": archive_id,
            "messages": [{"role": "user", "id": i, "content": "same fact"} for i in ids],
            "draft": {"provenance_ids": [ref]}})}]}
    identities = IdentityBindings()
    r = record()
    r.request.body = request(old_user, archive, ["msg_" + "a"*12, "msg_" + "b"*12], before)
    identities.register(r)
    proposal = identities.propose(r.request.body, request(new_user, current, ["msg_" + "c"*12, "msg_" + "d"*12], after))
    assert proposal is not None
    identities.commit(proposal)
    response = ProviderResponse(status=200, body={"choices": [{"message": {"tool_calls": [{
        "function": {"name": "extract_entity", "arguments": json.dumps({
            "provenance_ids": [before], "content": before})}}]}}]})
    args = json.loads(json.loads(identities.response(response).body_bytes())["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"])
    assert args == {"provenance_ids": [after], "content": before}


def test_transient_ids_restore_and_preserve_source():
    r=record();m=matcher(r)
    got=m.match(changed(r,"fact 42"),TraceScope())
    assert got.response.body_bytes()==b'{"id":"msg_bbbbbbbbbbbb"}'
    assert r.response.body=={"id":"msg_aaaaaaaaaaaa"}
    assert m.snapshot().matched==1 and m.snapshot().remaining==0


@pytest.mark.parametrize("what", ["content","model","temperature","path"])
def test_business_or_protocol_changes_cannot_match(what):
    r=record();req=changed(r,"fact 43" if what=="content" else "fact 42")
    if what in ("model","temperature"):req.body[what]="other" if what=="model" else 0
    if what=="path":req.path="/other"
    m=matcher(r)
    assert m.match(req,TraceScope()) is None
    assert m.snapshot().mismatched==1 and m.snapshot().remaining==1
    assert m.match(changed(r,"fact 42"),TraceScope()) is not None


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
    assert m.match(changed(r, "fact 42"), TraceScope()) is None
    assert m.match(r.request, TraceScope()) is not None


def test_copies_do_not_allow_two_actual_ids_for_one_recorded_id():
    r=record()
    m=ReplayMatcher(records=[r], match_mode="strict", copies=2, identity_policy="ogmemory-ids/1")
    assert m.match(changed(r,"fact 42"),TraceScope())
    req=changed(r,"fact 42")
    req.body=json.loads(json.dumps(req.body).replace("b"*24,"c"*24))
    assert m.match(req,TraceScope()) is None


def test_identity_policy_requires_strict_single_run():
    with pytest.raises(ValueError):
        ReplayMatcher(records=[record()],match_mode="compat",copies=1,identity_policy="ogmemory-ids/1")
