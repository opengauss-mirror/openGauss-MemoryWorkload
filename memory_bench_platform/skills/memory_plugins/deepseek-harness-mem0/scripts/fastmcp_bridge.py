"""Expose a single scoped Mem0 operation over stdio for one DSH turn."""
import json
import sys
from pathlib import Path

import httpx


def operation(spec, ingest):
    """Retain only the permitted POST and its model-visible argument."""
    path, name, field = (("/memories", "add_memories", "messages") if ingest
                         else ("/search", "search_memories", "query"))
    op = spec["paths"][path]["post"]
    schema = op["requestBody"]["content"]["application/json"]["schema"]
    if "$ref" in schema:
        schema = spec["components"]["schemas"][schema["$ref"].split("/")[-1]]
    fields = schema["properties"]
    if ("user_id" if ingest else "filters") not in fields:
        raise ValueError("Mem0 endpoint does not support user scoping")
    body = {"type": "object", "required": [field], "properties": {field: fields[field]},
            "additionalProperties": False}
    post = {"operationId": name, "responses": {"200": {"description": "Mem0 results"}},
            "requestBody": {"required": True, "content": {"application/json": {"schema": body}}}}
    return {"openapi": spec["openapi"], "info": {"title": "Mem0", "version": "1"},
            "paths": {path: {"post": post}}, "components": {"schemas": spec["components"]["schemas"]}}


def check_arguments(args, history):
    """Apply the same model-visible argument contract before dispatch and during audit."""
    if history is not None:
        if args != {"messages": [{"role": "user", "content": history}]}:
            raise ValueError("Mem0 did not receive the exact history")
    elif (not isinstance(args, dict) or set(args) != {"query"}
          or not isinstance(args["query"], str) or not args["query"].strip()):
        raise ValueError("Invalid Mem0 query")


def checked_results(data, user, ingest):
    """Require synchronous, in-scope results both before delivery and at receipt verification."""
    def check(record):
        if not isinstance(record, dict):
            raise ValueError("Invalid Mem0 result")
        status = record.get("status")
        if record.get("error") or record.get("event_id") or (
            status is not None and str(status).strip().lower() not in {"ok", "success", "succeeded", "completed"}
        ):
            raise ValueError("Mem0 operation failed or did not complete synchronously")
        if record.get("user_id") not in (None, user):
            raise ValueError("Mem0 response belongs to another user")

    check(data)
    rows = data.get("results")
    if not isinstance(rows, list):
        raise ValueError("Missing Mem0 results list")
    for row in rows:
        check(row)
        if not row.get("id") or not isinstance(row.get("memory"), str) or not row["memory"].strip():
            raise ValueError("Invalid Mem0 result")
    if ingest and not any(row.get("event") in ("ADD", "UPDATE") for row in rows):
        raise ValueError("Mem0 confirmed no memory write")
    return rows


class ScopedTransport(httpx.AsyncHTTPTransport):
    """Bind identity at the HTTP boundary even if a client ignores the MCP schema."""

    def __init__(self, user, history):
        super().__init__(trust_env=False)
        self.user = user
        self.history = history
        self.written = False

    def payload(self, method, path, args):
        path_expected = "/memories" if self.history is not None else "/search"
        if method != "POST" or path != path_expected:
            raise ValueError("Invalid Mem0 operation")
        check_arguments(args, self.history)
        if self.history is not None:
            if self.written:
                raise ValueError("Repeated Mem0 write")
            self.written = True
            return {"messages": args["messages"], "user_id": self.user}
        return {"query": args["query"], "filters": {"user_id": self.user}}

    async def handle_async_request(self, request):
        data = self.payload(request.method, request.url.path, json.loads(request.content))
        headers = {"X-API-Key": request.headers["X-API-Key"]} if "X-API-Key" in request.headers else {}
        bound = httpx.Request("POST", request.url.copy_with(query=None), headers=headers,
                              json=data, extensions=request.extensions)
        response = await super().handle_async_request(bound)
        try:
            # FastMCP can include HTTP error bodies in tool output. Never forward an unchecked body.
            if not response.is_success or response.status_code == 202:
                raise ValueError("Mem0 did not return a synchronous success response")
            await response.aread()
            checked_results(response.json(), self.user, self.history is not None)
            return response
        finally:
            await response.aclose()


def serve(binding):
    from fastmcp import FastMCP

    headers = {"X-API-Key": binding["key"]} if binding["key"] else {}
    res = httpx.get(binding["url"] + "/openapi.json", headers=headers, trust_env=False, timeout=15)
    res.raise_for_status()
    spec = operation(res.json(), binding["history"] is not None)
    client = httpx.AsyncClient(base_url=binding["url"], headers=headers, timeout=285, trust_env=False,
                              transport=ScopedTransport(binding["user"], binding["history"]))
    FastMCP.from_openapi(openapi_spec=spec, client=client).run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    serve(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")))
