import asyncio
import json
import sys
from contextlib import nullcontext
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from memory_bench_platform.integration import build_run_contract

runner = import_module("skills.agents.deepseek-harness.scripts.run_task")
adapter = import_module("skills.memory_plugins.deepseek-harness-mem0.scripts.native_turn")
lifecycle = import_module("skills.agents.deepseek-harness.scripts.plugin_lifecycle")
plugin = runner.runtime.load_binding("deepseek-harness-mem0")
bridge = import_module("skills.memory_plugins.deepseek-harness-mem0.scripts.fastmcp_bridge")
history = "History header\nCaroline went to a support group."


def request(phase="ingest", scope="run:sample"):
    return {"task_id": phase, "messages": [{"role": "user", "content": history}],
            "metadata": {"memory_integration": "agent_plugin", "memory_plugin_id": plugin.id,
                         "purpose": "memory_" + phase, "scope_id": scope}}


def pair(tool, args, rows, cid="one"):
    return [
        {"type": "tool/call", "data": {"callId": cid, "name": tool, "arguments": json.dumps(args)}},
        {"type": "tool/result", "data": {"message": {"toolCallId": cid, "isError": False,
            "content": [{"text": json.dumps({"results": rows})}]}}},
    ]


write = pair(adapter.ADD, {"messages": [{"role": "user", "content": history}]}, [{"event": "ADD", "id": "1", "memory": "Caroline"}])
search = pair(adapter.SEARCH, {"query": "Caroline"}, [])


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setenv("MEM0_API_URL", "http://localhost:8000")
    monkeypatch.setenv("MEM0_API_KEY", "test-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    versions = {"fastmcp": "2.14.5", "mcp": "1.30.0"}
    monkeypatch.setattr(adapter.metadata, "version", lambda name: versions.get(name, "0.2.1rc2"))
    return tmp_path


@pytest.mark.parametrize("benchmark", ["locomo", "longmemeval", "beam"])
def test_tool_contract(benchmark):
    c = build_run_contract(benchmark, "deepseek-harness", "mem0", "agent_plugin")
    assert c["selection"]["memory_plugin_id"] == plugin.id
    assert c["memory_plugin_runtime"]["capabilities"]["agent_tool_ingest"]
    assert c["memory_plugin_runtime"]["capabilities"]["agent_tool_recall"]
    assert c["memory_plugin_runtime"]["package"]["version"] == "2.14.5"
    assert "recall_config" not in c["memory_runtime"]


def test_namespace_and_tool_filters(configured):
    def args(phase, scope):
        root = configured / (phase + scope.replace(":", "-"))
        root.mkdir()
        with runner.runtime.native_turn(request(phase, scope), root) as turn:
            patch = json.loads(Path(turn.patches[0]).read_text())
            assert {"id": "mcp-resources", "disabled": True} in patch
            cfg = patch[-1]["insert"][0]["config"]
            assert cfg["transport"] == "stdio" and "test-key" not in json.dumps(cfg)
            return json.loads(Path(cfg["args"][-1]).read_text())

    ingest = args("ingest", "r:a")
    qa = args("qa", "r:a")
    assert qa["user"] == ingest["user"] != args("qa", "r:b")["user"]
    assert qa["user"] != args("qa", "r2:a")["user"]
    assert qa["history"] is None and ingest["history"] == history


def test_transport_binds_identity_before_http():
    write_scope = bridge.ScopedTransport("a", history)
    read_scope = bridge.ScopedTransport("b", None)
    args = {"messages": [{"role": "user", "content": history}]}
    for invalid in (dict(args, user_id="b"), dict(args, infer=False), {"messages": []}):
        with pytest.raises(ValueError):
            write_scope.payload("POST", "/memories", invalid)
    assert write_scope.payload("POST", "/memories", args) == dict(args, user_id="a")
    for scope in (write_scope, read_scope):
        with pytest.raises(ValueError):
            scope.payload("POST", "/memories", args)
    with pytest.raises(ValueError):
        read_scope.payload("POST", "/search", {"query": "x", "filters": {"user_id": "a"}})
    assert read_scope.payload("POST", "/search", {"query": "x"}) == {"query": "x", "filters": {"user_id": "b"}}


def test_openapi_limits_visible_operations():
    spec = {"openapi": "3.1.0", "paths": {"/reset": {"post": {}}}, "components": {"schemas": {}}}
    for path, field, scope in [("/memories", "messages", "user_id"), ("/search", "query", "filters")]:
        schema = {"properties": {field: {}, scope: {}}}
        spec["paths"][path] = {"get": {}, "post": {"requestBody": {"content": {"application/json": {"schema": schema}}}}}
    for ingest, path, field in [(True, "/memories", "messages"), (False, "/search", "query")]:
        paths = bridge.operation(spec, ingest)["paths"]
        assert list(paths) == [path] and list(paths[path]) == ["post"]
        schema = paths[path]["post"]["requestBody"]["content"]["application/json"]["schema"]
        assert list(schema["properties"]) == [field]


@pytest.mark.parametrize("phase,events", [
    ("qa", write), ("qa", search[:1] + write), ("ingest", write[:1]), ("ingest", []),
    ("qa", pair(adapter.SEARCH, {"query": "test", "filters": {"user_id": "other"}}, [])),
    ("ingest", write + write), ("ingest", search),
    ("ingest", pair(adapter.ADD, {"messages": [{"role": "user", "content": history}]}, [])),
    ("ingest", pair(adapter.ADD, {"messages": [{"role": "user", "content": history + " runtime"}]}, [{"event": "ADD"}])),
    ("ingest", pair(adapter.ADD, {"messages": [{"role": "user", "content": history}], "infer": False}, [{"event": "ADD"}])),
    ("qa", [search[0], {"type": "tool/result", "data": {"message": {
        "toolCallId": "one", "content": [{"text": "Error searching memory"}]}}}]),
])
def test_invalid_receipt(configured, phase, events):
    with runner.runtime.native_turn(request(phase), configured) as turn:
        turn.on_completed(events)
        assert turn.receipt["status"] == "violation"


@pytest.mark.parametrize("phase,body", [
    ("qa", {"results": [{"id": "1", "memory": "ok"},
                        {"id": "2", "memory": "private", "user_id": "other"}]}),
    ("ingest", {"results": [{"id": "1", "memory": "private", "event": "ADD", "user_id": "other"}]}),
    ("qa", {"error": "failed", "results": []}),
    ("qa", {"event_id": "async", "results": []}),
    ("qa", {"status": "ERROR", "results": []}),
    ("qa", {"results": [{"id": "1", "memory": "private", "status": "Failed"}]}),
    ("ingest", {"status": "PENDING", "results": [{"id": "1", "memory": "x", "event": "ADD"}]}),
    ("ingest", {"results": [{"id": "1", "memory": "x", "event": "ADD", "status": "pending"}]}),
])
def test_reject_before_delivery_and_during_receipt_check(configured, monkeypatch, phase, body):
    ingest = phase == "ingest"
    args = {"messages": [{"role": "user", "content": history}]} if ingest else {"query": "test"}
    path = "/memories" if ingest else "/search"

    async def send(self, request):
        return httpx.Response(200, json=body)

    async def deliver():
        transport = bridge.ScopedTransport("current", history if ingest else None)
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(ValueError) as exc:
                await client.post("http://localhost" + path, json=args)
            assert "private" not in str(exc.value)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    asyncio.run(deliver())
    events = pair(adapter.ADD if ingest else adapter.SEARCH, args, [])
    events[1]["data"]["message"]["content"][0]["text"] = json.dumps(body)
    with runner.runtime.native_turn(request(phase), configured) as turn:
        turn.on_completed(events)
        assert turn.receipt["status"] == "violation"
        assert not turn.receipt["calls"]


def test_transport_preserves_success_and_hides_http_errors(monkeypatch):
    bodies = [{"results": []}, {"results": [{"id": "1", "memory": "ok", "user_id": "current"}]}]
    replies = iter([(200, body) for body in bodies] + [(202, bodies[0]), (500, {"error": "private"})])

    async def send(self, request):
        status, body = next(replies)
        return httpx.Response(status, stream=httpx.ByteStream(json.dumps(body).encode()))

    async def deliver():
        async with httpx.AsyncClient(transport=bridge.ScopedTransport("current", None)) as client:
            for expected in bodies:
                response = await client.post("http://localhost/search", json={"query": "x"})
                assert response.json() == expected
            for _ in range(2):
                with pytest.raises(ValueError, match="synchronous success"):
                    await client.post("http://localhost/search", json={"query": "x"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    asyncio.run(deliver())


def mock_answer(monkeypatch, events, reason="completed", text="answer"):
    answer = SimpleNamespace(events=events, finish_reason=reason, final_response=text)
    sdk = SimpleNamespace(DeepSeekHarness=lambda **kwargs: nullcontext(SimpleNamespace(run=lambda text: answer)))
    monkeypatch.setitem(sys.modules, "deepseek_harness", sdk)


@pytest.mark.parametrize("phase,events,reason,text", [
    ("ingest", search, "completed", "answer"),
    ("ingest", [], "completed", "answer"),
    ("qa", write, "completed", ""),
    ("qa", write, "length", "partial"),
])
def test_invalid_write_or_incomplete_answer_still_fails(configured, monkeypatch, phase, events, reason, text):
    mock_answer(monkeypatch, events, reason, text)
    result = runner.answer(request(phase))
    assert result["status"] == "failed" and "agent_answer" not in result


def test_qa_violation_reaches_report_and_invalidates_score(configured, monkeypatch):
    from memory_bench_platform.cli import (
        _apply_native_run_validity, _extract_case_result_rows, _summarize_native_evaluation,
    )
    from memory_bench_platform.protocol import (
        CaseRecord, ExecutionSpec, MemoryPluginTaskOutput, StepRecord, WorkflowRuntimeContext,
    )
    from memory_bench_platform.workflow import execute_cases

    mock_answer(monkeypatch, write)  # Only search is allowed in QA.
    ctx = WorkflowRuntimeContext(
        run_id="run", run_dir=str(configured), benchmark_id="locomo", agent_id=plugin.agent,
        memory_integration="agent_plugin", memory_plugin_id=plugin.id, memory_id=plugin.memory,
        run_contract={"memory_plugin_runtime": {"actions": ["before_agent", "after_agent"],
                                                "capabilities": {"agent_tool_recall": True}}},
    )
    for action, inputs in [("prepare", {"scope_id": "run:sample"}),
                           ("set_phase", {"phase": "ingest"}), ("set_phase", {"phase": "qa"})]:
        lifecycle.execute(dict(runtime_context=ctx.model_dump(), action=action, inputs=inputs), plugin)

    def hook(skill, task):
        proof = lifecycle.execute(task.model_dump(), plugin)
        return MemoryPluginTaskOutput(status="ok", state="completed", output=proof)

    monkeypatch.setattr("memory_bench_platform.workflow.run_memory_plugin_task", hook)
    monkeypatch.setattr("memory_bench_platform.workflow.run_agent_task",
                        lambda skill, task: runner.answer(task.model_dump()))
    cases = [CaseRecord(case_id="q", run_id="run", title="q", goal="answer", capability="memory/question-answering",
                        reference={"evaluation_target": "qa_answer", "expected_answer": "answer",
                                   "expected_step_id": "q"})]
    steps = [StepRecord(step_id="q", case_id="q", name="answer", operator_kind="agent",
                        inputs={"question": "question", "metadata": request("qa")["metadata"]})]
    output = execute_cases(run_id="run", agent_id=plugin.agent, cases=cases, steps=steps,
                           execution_spec=ExecutionSpec(), runtime_context=ctx, run_dir=configured)
    judges, results = output["judge_results"], output["step_results"]
    row, = _extract_case_result_rows(cases, judges, results)
    assert row["qa_memory_verification"] == {"status": "violation", "reason": "Unexpected tool in Mem0 turn"}
    summary = _apply_native_run_validity(_summarize_native_evaluation(cases, steps, judges, results))
    assert summary["qa_memory_verification"]["violations"]["cases"] == 1
    assert summary["raw_benchmark_score"] == 1.0 and summary["benchmark_score"] is None
    assert summary["run_validity"]["reasons"] == ["qa_memory_access_violation"]


@pytest.mark.parametrize("events", [[], search[:1], search[1:], search[::-1],
                                   search + pair(adapter.SEARCH, {"query": "next"}, [], "two")[:1]])
def test_missing_search_receipt_keeps_answer(configured, monkeypatch, events):
    mock_answer(monkeypatch, events)
    result = runner.answer(request("qa"))
    assert result["status"] == "ok" and result["agent_answer"] == "answer"
    receipt = result["raw"]["memory_receipt"]
    assert receipt["status"] == "unverified" and receipt["reason"]


def test_ingest_and_multiple_read_only_searches(configured, monkeypatch):
    ctx = dict(run_dir=str(configured), run_id="run", memory_integration="agent_plugin",
               memory_plugin_id=plugin.id, agent_id=plugin.agent, memory_id=plugin.memory)

    def call(action, **inputs):
        return lifecycle.execute(dict(runtime_context=ctx, action=action, inputs=inputs), plugin)

    class SDK:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def run(self, text):
            ingest = text == f"<history>{history}</history>"
            events = write if ingest else search + pair(adapter.SEARCH, {"query": "support"}, [], "two")
            usage = {"inputTokens": 5, "outputTokens": 3, "cacheReadTokens": 7, "totalTokens": 15}
            return SimpleNamespace(events=events + [{"type": "assistant/message", "data": {"usage": usage}}],
                                   final_response="INGEST_OK" if ingest else "yes", finish_reason="completed")

    monkeypatch.setitem(sys.modules, "deepseek_harness", SimpleNamespace(DeepSeekHarness=SDK))
    call("validate")
    call("prepare", scope_id="run:sample")
    for phase in ("ingest", "qa"):
        call("set_phase", phase=phase)
        req = request(phase)
        req["system_prompt"] = call("before_agent", agent_request=req)["system_prompt_suffix"]
        assert (adapter.ADD if phase == "ingest" else adapter.SEARCH) in req["system_prompt"]
        result = runner.answer(req)
        assert result["status"] == "ok"
        assert result["raw"]["usage"]["events"][0]["inputTokens"] == 5
        proof = call("after_agent", agent_request=req, agent_result=result)
        if phase == "ingest":
            assert proof["captured"]
        else:
            assert proof["qa_memory_status"] == "verified"
            assert len(result["raw"]["memory_receipt"]["calls"]) == 2
    assert call("finalize")["phase"] == "finished"
