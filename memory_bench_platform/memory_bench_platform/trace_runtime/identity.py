"""Opt-in reversible identities in oGMemory model-request metadata."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import re
from urllib.parse import quote, unquote

from .json_codec import canonical_json, unique_object
from .protocol import ProviderResponse, TraceStreamFrame

_TOKEN = re.compile(
    r"(?<![A-Za-z0-9])(?:mbp-(?:user-|agent-|account-|qa-)?[a-f0-9]{24}"
    r"|memory-bench-[a-f0-9]{24}|msg_[a-f0-9]{12}|[0-9]{8}_[0-9]{6}_[a-f0-9]{8}|[0-9]{14}_[a-f0-9]{8})(?![A-Za-z0-9])"
)
_REFERENCE = re.compile(r"(?:prov:1:[^\s\"']+|ctx://memory-bench-[a-f0-9]{24}/[^\s\"']+)")
_KEYS = frozenset({"current_user", "user_id", "account_id", "agent_id", "archive_id", "session_id"})
_IDENTITY_LINE = re.compile(
    r"(?m)^(The user \(the human you serve\) is identified as '|"
    r"  - Their name in a \[Name\]: prefix if it matches '|"
    r"  - Any alias or nickname that resolves to ')(mbp-user-[a-f0-9]{24})('\.?)$"
)
_PROMPTS = (
    "Select the memory types needed", "Decide identity only for these topic memories",
    "Partition these event drafts by actual occurrence", "Qualify this occurrence draft against the supplied",
)
_URI_TOOLS = {"read": "uri", "list": "uri", "get_access_stats": "uri", "edit_memory": "target_uri", "append_memory": "target_uri"}
_TOOLS = {"extract_" + n for n in ("profile", "preference", "entity", "event", "case", "pattern", "skill", "tool")} | set(_URI_TOOLS)
_ARRAY = object()  # JSON object member names cannot impersonate an array position.
_ROW_REFERENCE_PATHS = frozenset(
    path
    for row in (("draft",), ("drafts", _ARRAY), ("targets", _ARRAY), ("items", _ARRAY), ("existing_indices", _ARRAY))
    for path in (row + ("uri",), row + ("target_uri",), row + ("provenance_ids", _ARRAY))
)
_MEMORY_DIRS = (
    "memories/entities", "memories/preferences", "memories/patterns", "memories/skills",
    "memories/tools", "memories/cases", "memories/events", "memories/experiences", "skills",
)
_REFERENCE_LINE = re.compile(
    r"(?m)^(Identity catalog: category=[a-z_]+ directory=|\[(?:(?:Related|Recent) )?[a-z_]+\] URI: )"
    r"(ctx://memory-bench-[a-f0-9]{24}/[^\s]+)$"
)


@dataclass(frozen=True)
class IdentityShape:
    canonical: str
    tokens: tuple[str, ...]
    layout: tuple[int, tuple[int, ...]] | None = None


def _token_kind(raw: str) -> str:
    if raw.startswith(("mbp-", "memory-bench-")):
        return "-".join(raw.split("-")[:-1])
    return "message" if raw.startswith("msg_") else "archive" if "_" in raw[:9] else "memory"


def _rewrite_json(text, start, transform=None, *, root=None):
    """Apply a metadata transform or render string edits in a parsed envelope."""
    if root is None:
        root = json.loads(text[start:], object_pairs_hook=unique_object)
    # Unique keys let us visit string spans (including keys) in source order.
    spans, parts, cursor = re.finditer(r'"(?:[^"\\]++|\\.)*+"', text[start:]), [], 0

    def visit(value, path=(), parent=None):
        nonlocal cursor
        if isinstance(value, dict):
            for key, child in value.items():
                next(spans)
                visit(child, path + (key,), value)
        elif isinstance(value, list):
            for child in value:
                visit(child, path + (_ARRAY,), parent)
        elif isinstance(value, str):
            span = next(spans)
            original, changed = (value, transform(value, path, parent)) if transform else (json.loads(span[0]), value)
            if changed != original:
                parts.extend((text[cursor:start + span.start()], json.dumps(changed, ensure_ascii=False)))
                cursor = start + span.end()

    visit(root)
    parts.append(text[cursor:])
    return "".join(parts)


def _reference(value, replace):
    if value.startswith("prov:1:"):
        parts = value.split(":")
        if len(parts) != 5 or parts[2] not in ("archive", "memory"):
            return value
        source, detail = unquote(parts[3]), unquote(parts[4])
        def atomic(item):
            return _TOKEN.sub(replace, item) if _TOKEN.fullmatch(item) else item
        updated = (
            (atomic(source), ",".join(map(atomic, detail.split(","))))
            if parts[2] == "archive"
            else (_reference(source, replace) if source.startswith("ctx://") else source, detail)
        )
        for index, (old, new) in enumerate(zip((source, detail), updated), 3):
            if old != new:
                parts[index] = quote(new, safe="")
        return ":".join(parts)
    if not value.startswith("ctx://"):
        return _TOKEN.sub(replace, value)
    # These memory keys are stable business identities, even when they look transient.
    for directory in _MEMORY_DIRS:
        prefix, separator, key = value.partition("/" + directory + "/")
        if not separator:
            continue
        if directory in ("memories/cases", "memories/events"):
            name, slash, child = key.partition("/")
            if suffix := re.search(r"_[0-9]{14}_[a-f0-9]{8}$", name):
                key = name[:suffix.start()] + _TOKEN.sub(replace, name[suffix.start():]) + slash + child
            elif directory == "memories/events" and re.fullmatch(r"[0-9]{8}_?[0-9]{6}_[a-f0-9]{8}", name):
                key = _TOKEN.sub(replace, name) + slash + child
        return _TOKEN.sub(replace, prefix) + separator + key
    return _TOKEN.sub(replace, value)


def _metadata(value, path, parent, replace, *, tool=None):
    """Only declared member paths carry identities; business subtrees are opaque."""
    atomic = not tool and len(path) == 1 and path[0] in _KEYS
    message = not tool and path in {("messages", _ARRAY, "id"), ("source", _ARRAY, "id")}
    if (atomic or (message and isinstance(parent, dict) and "role" in parent)) and _TOKEN.fullmatch(value):
        return _TOKEN.sub(replace, value)
    if tool:
        reference = path == (_URI_TOOLS[tool],) if tool in _URI_TOOLS else path in {("target_uri",), ("provenance_ids", _ARRAY)}
    else:
        reference = path in _ROW_REFERENCE_PATHS
    return _reference(value, replace) if reference and (_REFERENCE.fullmatch(value) or _TOKEN.fullmatch(value)) else value


def _request_text(value, replace):
    pattern = r"Runtime input \(JSON\):[ \t\r\n]*" if value.startswith(_PROMPTS[0]) else r'\n(?=\{")'
    if not value.startswith(_PROMPTS) or not (marker := re.search(pattern, value)):
        return value
    try:
        return _rewrite_json(value, marker.end(), lambda v, p, parent: _metadata(v, p, parent, replace))
    except ValueError:
        return value


def _reviewed_text(text, positions, replace):
    lines = text.split("\n")
    for i in positions:
        if not 0 < i < len(lines):
            raise ValueError("invalid_metadata_lines")
        if ref := _REFERENCE_LINE.fullmatch(lines[i]):
            lines[i] = ref[1] + _reference(ref[2], replace)
        elif _IDENTITY_LINE.fullmatch(lines[i]):
            lines[i] = _TOKEN.sub(replace, lines[i])
        else:
            raise ValueError("invalid_metadata_lines")
    return "\n".join(lines)


def _rewrite(value, replace, layout=None):
    if not isinstance(value, dict) or not isinstance(value.get("messages"), list):
        return value
    messages = list(value["messages"])
    for i, message in enumerate(messages):
        if isinstance(message, dict) and "role" in message and isinstance(message.get("id"), str):
            messages[i] = dict(message, id=_metadata(message["id"], ("messages", _ARRAY, "id"), message, replace))
        elif layout and i == layout[0]:
            text, lines = message["content"], layout[1]
            messages[i] = dict(message, content=_reviewed_text(text, lines, replace) if lines else _request_text(text, replace))
    return dict(value, messages=messages)


def _indexed(items):
    if isinstance(items, list):
        for pos, item in enumerate(items):
            if isinstance(item, dict):
                yield item["index"] if type(item.get("index")) is int else pos, item


def _collect_envelopes(parts):
    lines, entries = [part.splitlines(keepends=True) for part in parts], []

    def add(rows, indices, prefix):
        try:
            text = b"\n".join(rows[i][len(prefix):].rstrip(b"\r\n") for i in indices).decode()
            obj = json.loads(text, object_pairs_hook=unique_object)
        except ValueError:
            return
        if isinstance(obj, dict):
            entries.append((obj, text, rows, indices, prefix))

    for part, rows in zip(parts, lines):
        if part.lstrip().startswith(b"{"):
            add(rows, range(len(rows)), b"")
            continue
        indices = []
        for i, line in enumerate(rows + [b"\n"]):
            if line.startswith(b"data:"):
                indices.append(i)
            elif indices and not line.rstrip(b"\r\n"):
                add(rows, indices, b"data:")
                indices = []
    return lines, entries


def _choice_messages(obj):
    for cid, choice in _indexed(obj.get("choices")):
        for field in ("message", "delta"):
            if isinstance(msg := choice.get(field), dict):
                yield cid, field, msg


def _restore_parts(parts, bindings):
    """Restore Chat Completions envelopes and declared tool arguments, including SSE."""
    lines, entries = _collect_envelopes(parts)
    groups = {}

    def restore_id(target):
        if isinstance(target.get("id"), str) and _TOKEN.fullmatch(target["id"]):
            target["id"] = bindings.get(target["id"], target["id"])

    def add_part(key, fn):
        if isinstance(fn, dict):
            group = groups.setdefault(key, {"name": "", "parts": []})
            group["name"] += fn["name"] if isinstance(fn.get("name"), str) else ""
            if isinstance(fn.get("arguments"), str):
                group["parts"].append(fn)

    for obj, *_ in entries:
        restore_id(obj)
        for cid, field, msg in _choice_messages(obj):
            for tid, tool in _indexed(msg.get("tool_calls")):
                restore_id(tool)
                add_part((cid, field, tid), tool.get("function"))
            add_part((cid, field, "legacy"), msg.get("function_call"))
    for group in groups.values():
        if group["name"] not in _TOOLS:
            continue
        try:
            restored = _rewrite_json(
                "".join(p["arguments"] for p in group["parts"]), 0,
                lambda v, p, parent: _metadata(v, p, parent, lambda m: bindings.get(m[0], m[0]), tool=group["name"]),
            )
        except ValueError:
            continue  # Keep malformed model output available to the ordinary fallback.
        offset = 0
        for index, part in enumerate(group["parts"]):
            end = offset + len(part["arguments"]) if index + 1 < len(group["parts"]) else len(restored)
            part["arguments"], offset = restored[offset:end], end
    for obj, text, rows, indices, prefix in entries:
        for i, line in zip(indices, _rewrite_json(text, 0, root=obj).encode().split(b"\n")):
            rows[i] = prefix + line + rows[i][len(rows[i].rstrip(b"\r\n")):]
    return [b"".join(rows) for rows in lines]


def shape_of(value, layout=None) -> IdentityShape:
    ids, tokens = {}, []

    def token(m):
        tokens.append(raw := m[0])
        return ids.setdefault(raw, f"<{_token_kind(raw)}-{len(ids)}>")

    body = _rewrite(value, token, layout)
    return IdentityShape(canonical_json([layout, body] if layout else body), tuple(tokens), layout)


def _layout_key(request):
    text = canonical_json(request.body)
    # Decode provenance separators only for layout lookup, never for comparison.
    text = _REFERENCE.sub(lambda m: unquote(m[0]) if m[0].startswith("prov:1:") else m[0], text)
    kinds = tuple(_token_kind(t) for t in _TOKEN.findall(text))
    return request.method.upper(), request.path, request.representation(), tuple(_TOKEN.split(text)), kinds


class IdentityBindings:
    """Matcher owns synchronization and commits bindings only on a complete match."""

    def __init__(self):
        self.forward, self.reverse, self.layouts = {}, {}, {}

    def register(self, record):
        body, proof = record.request.body, record.matching
        lines = proof.metadata_lines if proof else ()
        index = proof.metadata_message if proof and proof.metadata_message is not None else (0 if lines else None)
        layout = None
        if index is not None:
            messages = body.get("messages") if isinstance(body, dict) else None
            if (record.protocol != "openai-chat-completions" or proof.mode != "strict"
                    or not record.evidence_version or not isinstance(messages, list) or not 0 <= index < len(messages)):
                raise ValueError("invalid_metadata_message")
            msg = messages[index]
            if not isinstance(msg, dict) or msg.get("role") != "user" or "id" in msg or not isinstance(msg.get("content"), str):
                raise ValueError("invalid_metadata_message")
            if lines:
                if (len(messages) != 1 or tuple(sorted(set(lines))) != lines
                        or not msg["content"].startswith("== Existing Memories (DO NOT re-extract these — update or extend them) ==\n")):
                    raise ValueError("invalid_metadata_lines")
                _reviewed_text(msg["content"], lines, lambda m: m[0])
            layout = (index, lines)
        elif record.protocol != "openai-chat-completions":
            return None
        if self.layouts.setdefault(_layout_key(record.request), layout) != layout:
            raise ValueError("conflicting_metadata_lines")
        return layout

    def shape(self, request) -> IdentityShape:
        return shape_of(request.body, self.layouts.get(_layout_key(request)) if self.layouts else None)

    def propose(self, expected, actual, prepared_expected=None, prepared_actual=None):
        exp, act = prepared_expected or shape_of(expected), prepared_actual or shape_of(actual)
        if exp.canonical != act.canonical or len(exp.tokens) != len(act.tokens):
            return None
        forward, reverse = {}, {}
        for current, recorded in zip(act.tokens, exp.tokens):
            if (self.forward.get(current, forward.get(current, recorded)) != recorded
                    or self.reverse.get(recorded, reverse.get(recorded, current)) != current):
                return None
            if current not in self.forward:
                forward[current], reverse[recorded] = recorded, current
        if _rewrite(actual, lambda m: self.forward.get(m[0], forward.get(m[0], m[0])), act.layout) != expected:
            return None
        return forward, reverse

    def commit(self, proposal):
        self.forward.update(proposal[0])
        self.reverse.update(proposal[1])

    def response(self, response):
        if not self.reverse:
            return response
        body, *frames = _restore_parts([response.body_bytes(), *(f.body_bytes() for f in response.stream_frames)], self.reverse)
        return ProviderResponse(
            status=response.status, headers=response.headers,
            raw_body_base64=base64.b64encode(body).decode(),
            stream_frames=[TraceStreamFrame(ordinal=f.ordinal, raw_base64=base64.b64encode(raw).decode())
                           for f, raw in zip(response.stream_frames, frames)],
        )
