"""Opt-in reversible identities in oGMemory model-request metadata."""
from __future__ import annotations

import json
import re
from urllib.parse import quote, unquote

_TOKEN = re.compile(r"(?<![A-Za-z0-9])(?:mbp-(?:user-|agent-|account-|qa-)?[a-f0-9]{24}|memory-bench-[a-f0-9]{24}|msg_[a-f0-9]{12}|[0-9]{8}_[0-9]{6}_[a-f0-9]{8}|[0-9]{14}_[a-f0-9]{8})(?![A-Za-z0-9])")
_REFERENCE = re.compile(r"(?:prov:[^\s\"']+|ctx://memory-bench-[a-f0-9]{24}/[^\s\"']+)")
_KEYS = {"current_user", "user_id", "account_id", "agent_id", "provenance_ids", "archive_id", "session_id"}
_IDENTITY_LINE = re.compile(
    r"(?m)^(The user \(the human you serve\) is identified as '|"
    r"  - Their name in a \[Name\]: prefix if it matches '|"
    r"  - Any alias or nickname that resolves to ')(mbp-user-[a-f0-9]{24})('\.?)$")
_PROMPTS = ("Select the memory types needed", "Decide identity only for these topic memories",
            "Partition these event drafts by actual occurrence",
            "Qualify this occurrence draft against the supplied")
_TOOLS = {"extract_" + name for name in
          ("profile", "preference", "entity", "event", "case", "pattern", "skill", "tool")}
_URI_TOOLS = {"read": "uri", "list": "uri", "get_access_stats": "uri",
              "edit_memory": "target_uri", "append_memory": "target_uri"}
_TOOLS.update(_URI_TOOLS)
_ARRAY = object()  # JSON object member names cannot impersonate an array position.
_ROW_PATHS = {("draft",), ("drafts", _ARRAY), ("targets", _ARRAY),
              ("items", _ARRAY), ("existing_indices", _ARRAY)}
_REFERENCE_LINE = re.compile(
    r"(?m)^(Identity catalog: category=[a-z_]+ directory=|\[(?:(?:Related|Recent) )?[a-z_]+\] URI: )"
    r"(ctx://memory-bench-[a-f0-9]{24}/[^\s]+)$")


def _rewrite_json(text, start, transform):
    """Edit allowed string values while retaining all other JSON text verbatim."""
    decoder = json.JSONDecoder()
    edits = []
    fields = []

    def whitespace(pos):
        while pos < len(text) and text[pos] in " \t\r\n":
            pos += 1
        return pos

    def visit(pos, path=(), parent=None):
        value, end = decoder.raw_decode(text, pos)
        if isinstance(value, (dict, list)):
            cursor = whitespace(pos + 1)
            for index in range(len(value)):
                field = _ARRAY
                if isinstance(value, dict):
                    field, cursor = decoder.raw_decode(text, cursor)
                    cursor = whitespace(cursor)
                    cursor = whitespace(cursor + 1)  # colon
                cursor = visit(cursor, path + (field,), value if isinstance(value, dict) else parent)
                cursor = whitespace(cursor)
                if index + 1 < len(value):
                    cursor = whitespace(cursor + 1)  # comma
        elif isinstance(value, str):
            fields.append((pos, end, value, path, parent))
        return end

    end = visit(start)
    if text[end:].strip(" \t\r\n"):
        raise ValueError("invalid_metadata_json")
    for pos, end, value, path, parent in fields:
        changed = transform(value, path, parent)
        if changed != value:
            edits.append((pos, end, json.dumps(changed, ensure_ascii=False)))
    for left, right, replacement in reversed(edits):
        text = text[:left] + replacement + text[right:]
    return text


def _reference(value, replace):
    if value.startswith("prov:1:"):
        parts = value.split(":")
        if len(parts) != 5 or parts[2] not in ("archive", "memory"):
            return value
        source, detail = unquote(parts[3]), unquote(parts[4])
        if parts[2] == "archive":
            updated_source = _TOKEN.sub(replace, source) if _TOKEN.fullmatch(source) else source
            updated_detail = ",".join(
                _TOKEN.sub(replace, item) if _TOKEN.fullmatch(item) else item
                for item in detail.split(","))
        else:
            updated_source = _reference(source, replace) if source.startswith("ctx://") else source
            updated_detail = detail
        if updated_source != source:
            parts[3] = quote(updated_source, safe="")
        if updated_detail != detail:
            parts[4] = quote(updated_detail, safe="")
        return ":".join(parts)
    if value.startswith("ctx://"):
        # These memory keys are stable business identities, even when they look transient.
        for directory in ("memories/entities", "memories/preferences", "memories/patterns",
                          "memories/skills", "memories/tools", "memories/cases", "memories/events",
                          "memories/experiences", "skills"):
            prefix, separator, key = value.partition("/" + directory + "/")
            if separator:
                if directory in ("memories/cases", "memories/events"):
                    name, slash, child = key.partition("/")
                    # AppendOnlyPolicy adds only this final timestamp/UUID to the stable routing key.
                    suffix = re.search(r"_[0-9]{14}_[a-f0-9]{8}$", name)
                    if suffix:
                        key = name[:suffix.start()] + _TOKEN.sub(replace, name[suffix.start():]) + slash + child
                    elif directory == "memories/events" and re.fullmatch(r"[0-9]{8}_?[0-9]{6}_[a-f0-9]{8}", name):
                        # Older event references contain just the generated ID.
                        key = _TOKEN.sub(replace, name) + slash + child
                return _TOKEN.sub(replace, prefix) + separator + key
    return _TOKEN.sub(replace, value)


def _metadata(value, path, parent, replace, *, tool=None):
    """Only declared member paths carry identities; business subtrees are opaque."""
    atomic = not tool and len(path) == 1 and path[0] in _KEYS - {"provenance_ids"}
    message = not tool and path in {("messages", _ARRAY, "id"), ("source", _ARRAY, "id")}
    if (atomic or message and isinstance(parent, dict) and "role" in parent) and _TOKEN.fullmatch(value):
        return _TOKEN.sub(replace, value)
    if tool:
        reference = (path == (_URI_TOOLS[tool],) if tool in _URI_TOOLS
                     else path in {("target_uri",), ("provenance_ids", _ARRAY)})
    else:
        reference = any(path == row + (key,) for row in _ROW_PATHS for key in ("uri", "target_uri"))
        reference = reference or any(path == row + ("provenance_ids", _ARRAY) for row in _ROW_PATHS)
    if reference and (_REFERENCE.fullmatch(value) or _TOKEN.fullmatch(value)):
        return _reference(value, replace)
    return value


def _request_text(value, replace):
    if value.startswith(_PROMPTS):
        if value.startswith(_PROMPTS[0]):
            marker = "Runtime input (JSON):"
            if marker not in value:
                return value
            start = value.index(marker) + len(marker)
            while start < len(value) and value[start] in " \t\r\n":
                start += 1
        elif '\n{"' in value:
            start = value.index('\n{"') + 1
        else:
            return value
        try:
            return _rewrite_json(value, start, lambda v, p, parent: _metadata(v, p, parent, replace))
        except ValueError:
            return value
    if value.startswith("== Existing Memories (DO NOT re-extract these — update or extend them) =="):
        wrapper, newline, rest = value.partition("\n")
        if not newline:
            return value
        # Legacy bodies are unescaped and can impersonate subsequent metadata rows.
        # Only the first row has a boundary independent of memory content.
        first, newline, tail = rest.partition("\n")
        match = _REFERENCE_LINE.fullmatch(first)
        if match:
            return wrapper + "\n" + match[1] + _reference(match[2], replace) + newline + tail
        if first == "== IDENTITY ANCHOR ==":
            anchor, end, after = tail.partition("\n==\n")
            lines = anchor.splitlines()
            if end and len(lines) == 3 and all(_IDENTITY_LINE.fullmatch(line) for line in lines):
                anchor = _IDENTITY_LINE.sub(lambda m: m[1] + _TOKEN.sub(replace, m[2]) + m[3], anchor)
                return wrapper + "\n" + first + newline + anchor + end + after
    return value


def _legacy_content(body):
    messages = body.get("messages") if isinstance(body, dict) else None
    if isinstance(messages, list) and len(messages) == 1 and isinstance(messages[0], dict):
        message = messages[0]
        text = message.get("content")
        if (message.get("role") == "user" and "id" not in message and isinstance(text, str)
                and text.startswith("== Existing Memories (DO NOT re-extract these — update or extend them) ==\n")):
            return text
    return None


def _reviewed_text(text, positions, replace):
    lines = text.split("\n")
    for i in positions:
        if not 0 < i < len(lines):
            raise ValueError("invalid_metadata_lines")
        ref = _REFERENCE_LINE.fullmatch(lines[i])
        if ref:
            lines[i] = ref[1] + _reference(ref[2], replace)
        elif _IDENTITY_LINE.fullmatch(lines[i]):
            lines[i] = _TOKEN.sub(replace, lines[i])
        else:
            raise ValueError("invalid_metadata_lines")
    return "\n".join(lines)


def _rewrite(value, replace, lines=()):
    if not isinstance(value, dict):
        return value
    result = dict(value)
    if isinstance(value.get("content"), str):
        result["content"] = _request_text(value["content"], replace)
    if isinstance(value.get("messages"), list):
        messages = []
        for message in value["messages"]:
            if not isinstance(message, dict):
                messages.append(message)
                continue
            changed = dict(message)
            if "role" in message and isinstance(message.get("id"), str):
                changed["id"] = _metadata(message["id"], ("messages", _ARRAY, "id"), message, replace)
            if ("id" not in message and message.get("role") in ("user", "system", "developer")
                    and isinstance(message.get("content"), str)):
                changed["content"] = (_reviewed_text(message["content"], lines, replace)
                                      if lines else _request_text(message["content"], replace))
            messages.append(changed)
        result["messages"] = messages
    return result


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _restore_parts(parts, bindings):
    """Restore Chat Completions envelopes and declared tool arguments, including SSE."""
    lines = [part.splitlines(keepends=True) for part in parts]
    entries = []
    for index, part in enumerate(parts):
        try:
            obj = json.loads(part)
        except (ValueError, UnicodeDecodeError):
            data_indices = []
            for line_index, line in enumerate(lines[index] + [b"\n"]):
                if line.startswith(b"data:"):
                    data_indices.append(line_index)
                if line.rstrip(b"\r\n") or not data_indices:
                    continue
                indices, data_indices = data_indices, []
                data = b"\n".join(lines[index][i][5:].lstrip().rstrip(b"\r\n") for i in indices)
                try:
                    obj = json.loads(data)
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(obj, dict):
                    entries.append((index, indices, obj, _json(obj)))
        else:
            if isinstance(obj, dict):
                entries.append((index, None, obj, _json(obj)))

    def replace(m):
        return bindings.get(m[0], m[0])

    def protocol_id(obj):
        value = obj.get("id")
        if isinstance(value, str) and _TOKEN.fullmatch(value):
            obj["id"] = _TOKEN.sub(replace, value)

    groups = {}

    def tool_part(key, function):
        if not isinstance(function, dict):
            return
        group = groups.setdefault(key, dict(name="", parts=[]))
        if isinstance(function.get("name"), str):
            group["name"] += function["name"]
        if isinstance(function.get("arguments"), str):
            group["parts"].append(function)

    for _, _, obj, _ in entries:
        protocol_id(obj)
        choices = obj.get("choices")
        if not isinstance(choices, list):
            continue
        for choice_index, choice in enumerate(choices):
            if not isinstance(choice, dict):
                continue
            choice_id = choice.get("index") if type(choice.get("index")) is int else choice_index
            for field in ("message", "delta"):
                message = choice.get(field, {})
                if not isinstance(message, dict):
                    continue
                tools = message.get("tool_calls") or []
                if not isinstance(tools, list):
                    tools = []
                for tool_index, tool in enumerate(tools):
                    if not isinstance(tool, dict):
                        continue
                    protocol_id(tool)
                    tool_id = tool.get("index") if type(tool.get("index")) is int else tool_index
                    key = (choice_id, field, tool_id)
                    tool_part(key, tool.get("function"))
                tool_part((choice_id, field, "legacy"), message.get("function_call"))
    for group in groups.values():
        if group["name"] not in _TOOLS:
            continue
        arguments = "".join(p["arguments"] for p in group["parts"])
        try:
            restored = _rewrite_json(arguments, len(arguments) - len(arguments.lstrip(" \t\r\n")),
                lambda v, path, parent: _metadata(v, path, parent, replace, tool=group["name"]))
        except ValueError:
            continue  # Keep malformed model output available to the ordinary fallback.
        offset = 0
        for index, part in enumerate(group["parts"]):
            end = offset + len(part["arguments"]) if index + 1 < len(group["parts"]) else len(restored)
            part["arguments"] = restored[offset:end]
            offset = end
    result = list(parts)
    for index, indices, obj, original in entries:
        encoded = _json(obj)
        if encoded == original:
            continue
        if indices is None:
            result[index] = encoded.encode("utf-8")
        else:
            line = lines[index][indices[0]]
            ending = line[len(line.rstrip(b"\r\n")):]
            lines[index][indices[0]] = b"data: " + encoded.encode("utf-8") + ending
            for line_index in indices[1:]:
                lines[index][line_index] = b""
            result[index] = b"".join(lines[index])
    return result


def _shape(value, lines=()):
    ids = {}
    tokens = []
    def token(m):
        raw = m[0]
        tokens.append(raw)
        kind = "message" if raw.startswith("msg_") else "-".join(raw.split("-")[:-1]) if raw.startswith(("mbp-", "memory-bench-")) else "archive" if "_" in raw[:9] else "memory"
        return ids.setdefault(raw, f"<{kind}-{len(ids)}>")
    return _json(_rewrite(value, token, lines)), tokens


def _layout_key(text):
    # Distinguish placeholders from literal text and preserve the ID category.
    return (tuple(_TOKEN.split(text)), tuple(t[:-24] if t.startswith(("memory-bench-", "mbp-"))
                                            else "message" if t.startswith("msg_") else "timestamp"
                                            for t in _TOKEN.findall(text)))


class IdentityBindings:
    """Matcher owns synchronization and commits bindings only on a complete match."""
    def __init__(self):
        self.forward = {}
        self.reverse = {}
        self.layouts = {}

    def register(self, record):
        body = record.request.body
        text = _legacy_content(body)
        lines = record.matching.metadata_lines if record.matching else ()
        if lines:
            if (record.protocol != "openai-chat-completions" or not text
                    or record.matching.key_version != record.protocol + "/1" or record.matching.mode != "strict"
                    or tuple(sorted(set(lines))) != lines):
                raise ValueError("invalid_metadata_lines")
            _reviewed_text(text, lines, lambda m: m[0])
        if text:
            # This index only selects a layout. Matching still checks the entire
            # rewritten request and the per-round bijection before consuming it.
            key = _layout_key(text)
            if self.layouts.setdefault(key, lines) != lines:
                raise ValueError("conflicting_metadata_lines")

    def layout(self, body):
        text = _legacy_content(body) if self.layouts else None
        return self.layouts.get(_layout_key(text), ()) if text else ()

    def shape(self, body):
        lines = self.layout(body)
        return _shape(body, lines) if lines else _shape(body)

    def propose(self, expected, actual):
        return self.propose_prepared(expected, actual, self.shape(expected), self.shape(actual))

    def propose_prepared(self, expected, actual, prepared_expected, prepared_actual):
        expected_shape, old = prepared_expected
        actual_shape, new = prepared_actual
        if expected_shape != actual_shape:
            return None
        if len(old) != len(new):
            return None
        forward, reverse = {}, {}
        for current, recorded in zip(new, old):
            if (self.forward.get(current, forward.get(current, recorded)) != recorded
                    or self.reverse.get(recorded, reverse.get(recorded, current)) != current):
                return None
            if current not in self.forward:
                forward[current], reverse[recorded] = recorded, current
        if _rewrite(actual, lambda m: self.forward.get(m[0], forward.get(m[0], m[0])), self.layout(actual)) != expected:
            return None
        return forward, reverse

    def commit(self, proposal):
        self.forward.update(proposal[0])
        self.reverse.update(proposal[1])

    def response(self, response):
        from .protocol import ProviderResponse, TraceStreamFrame
        if not self.reverse:
            return response
        import base64
        frames = _restore_parts([f.body_bytes() for f in response.stream_frames], self.reverse)
        return ProviderResponse(status=response.status, headers=response.headers,
            raw_body_base64=base64.b64encode(_restore_parts([response.body_bytes()], self.reverse)[0]).decode(),
            stream_frames=[TraceStreamFrame(ordinal=f.ordinal, raw_base64=base64.b64encode(raw).decode())
                           for f, raw in zip(response.stream_frames, frames)])
