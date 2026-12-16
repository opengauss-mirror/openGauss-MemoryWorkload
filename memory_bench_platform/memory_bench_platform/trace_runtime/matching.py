from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
import base64
import hashlib
import json
import re
from threading import Lock
from typing import Iterable, Literal

from memory_bench_platform.protocol import TraceCounterSnapshot

from .protocol import CURRENT_EVIDENCE, ProviderRequest, TraceRecord, TraceScope, single_json
from . import identity
from .json_codec import _json
from .redaction import redact_json


MatchMode = Literal["strict", "fingerprint", "compat", "ordered"]


def _digest(value: object) -> str:
    canonical = _json(value).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def _typed(request, digest, *, bound=(), evidence=None):
    # Apply the same layers, in order, to live keys and partially bound legacy proofs.
    if evidence is None:
        evidence = CURRENT_EVIDENCE
    if bound == evidence:
        return digest
    media, params, encoding = request.representation()
    if "typed" in evidence and "typed" not in bound:
        digest = _digest([media, digest])
    if params and "parameters" in evidence and "parameters" not in bound:
        digest = _digest([digest, params])
    if encoding and "encoding" in evidence and "encoding" not in bound:
        digest = _digest(["content-encoding", encoding, digest])
    return digest


def _stored(record, digest):
    return _typed(record.request, digest, bound=record.evidence)


def identity_key(request, layout=None, *, shape=None, evidence=None):
    digest = _digest({"method": request.method.upper(), "path": request.path, "shape": shape or identity._shape(request.body, layout)[0]})
    return _typed(request, digest, evidence=evidence)


def reviewed_key(record, bindings=None):
    layout = (bindings or identity.IdentityBindings()).register(record)
    if layout and "reviewed" in record.evidence:
        if matching_key(record.request, "strict", record.scope) != _stored(record, record.matching.request_key):
            raise ValueError("metadata_requires_original_request")
        return identity_key(record.request, layout, evidence=record.evidence)

def _redacted(value):
    children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return "[REDACTED]" in value if isinstance(value, str) else any(map(_redacted, children))

def _has_float(value):
    if isinstance(value, dict):
        return any(map(_has_float, value.values()))
    if isinstance(value, list):
        return any(map(_has_float, value))
    return isinstance(value, float)


def body_digest(decoded, body, json_null):
    if body is None and decoded is not None:
        return hashlib.sha256(b"null" if json_null else decoded).hexdigest()


def protect_text(request, *, parsed_json):
    """Keep unparsed JSON out of the archive without changing strict matching."""
    if parsed_json or request.body_sha256 or not isinstance(request.body, str):
        return request
    content_type = request.content_type.lower()
    if "json" in content_type.partition(";")[0]:
        return request
    if "json" not in content_type and not request.body.lstrip("\ufeff\x00 \t\r\n").startswith(("{", "[")):
        return request
    return request.model_copy(update={"body": None, "body_sha256": body_digest(request.body.encode(), None, False)})


def _legacy_parameter_text(req):
    # Legacy parsers also stored failed JSON parses as UTF-8 strings. Only
    # trust wire length for unencoded, unredacted bodies with known framing.
    headers = {k.lower(): v for k, v in req.headers.items()}
    length = headers.get("content-length", "").strip()
    if (req.representation()[2] in ("", "identity") and "transfer-encoding" not in headers
            and re.fullmatch("[0-9]+", length) and not _redacted(req.body)):
        size, text_size = int(length), len(req.body.encode())
        # A quoted value needs two quotes in UTF-8, UTF-16 or UTF-32.
        quoted_min = min(text_size + 2, 2 * (len(req.body) + 2))
        if size == text_size and size < quoted_min:
            return True
        if size != text_size and size >= quoted_min:
            return False
    raise ValueError("trace_request_evidence_missing: re-record this channel")


def _body_request(record, ordered):
    """Recover old byte evidence only when the archived representation is unambiguous."""
    req, proof = record.request, record.matching
    missing = "trace_request_evidence_missing: re-record this channel"
    if ordered and "opaque_body" in record.evidence:
        if req.body is None and not req.body_sha256:
            raise ValueError(missing)
        return req
    media, _, encoding = req.representation()
    if req.body is None and req.raw_body_base64 is not None:
        return req
    if req.body is None:
        # Older captures dropped compressed or binary bytes. A null digest can
        # still prove a JSON null, but the archived None alone cannot.
        if ordered and proof and proof.request_key and single_json(media):
            null = req.model_copy(update={"raw_body_base64": base64.b64encode(b"null").decode()})
            if matching_key(null, "strict", record.scope) == _stored(record, proof.request_key):
                return null
        # The legacy reader consumed zero bytes without either framing header.
        headers = {k.lower(): v for k, v in req.headers.items()}
        length = headers.get("content-length", "0").strip()
        if (ordered and encoding in ("", "identity") and "transfer-encoding" not in headers
                and re.fullmatch("0+", length)):
            return req.model_copy(update={"body_sha256": body_digest(b"", None, False)})
        raise ValueError(missing)
    if "json" not in media:
        if ("json" in req.content_type.lower() and isinstance(req.body, str)
                and not ("typed" in record.evidence and proof.mode in ("strict", "fingerprint"))):
            if _legacy_parameter_text(req):
                raw = base64.b64encode(req.body.encode()).decode()
                return req.model_copy(update={"body": None, "raw_body_base64": raw})
        return req
    if single_json(media):
        # A /1 JSON string may equally have been an unparseable, unquoted body.
        if isinstance(req.body, str) and not (proof and proof.request_key):
            raise ValueError(missing)
        return req
    if not isinstance(req.body, str):
        if ordered:
            return req
        raise ValueError(missing)  # Parsed single values lost the original stream bytes.
    lines = [line for line in req.body.split("\n") if line.strip()]
    if len(lines) < 2 or _redacted(req.body):
        raise ValueError(missing)
    try:
        for line in lines:
            json.loads(line)
    except ValueError as exc:
        raise ValueError(missing) from exc
    raw = req.body.encode()
    if encoding in ("", "identity") and req.headers.get("content-length", str(len(raw))) != str(len(raw)):
        raise ValueError(missing)
    return req.model_copy(update={"body": None, "raw_body_base64": base64.b64encode(raw).decode()})


def _recorded_parser(record, ordered, precise):
    req = record.request
    if "json" not in req.content_type.lower():
        return None
    media = req.content_type.partition(";")[0].strip().lower()
    strict = record.matching is not None and record.matching.mode in ("strict", "fingerprint")
    if "json" in media:
        if not ordered or single_json(media):
            return None
        byte_key = "opaque_body" if strict else "ordered_stream_bytes"
        return not (precise and byte_key in record.evidence)
    # Strict evidence ignored JSON in parameters from v4. Ordered replay
    # follows the recorded body, which may instead be a permissive capture.
    if "typed" in record.evidence:
        return ordered and not strict
    if not ordered and "digest" in record.evidence and isinstance(req.body, str):
        return not _legacy_parameter_text(req)
    return True


def strict_evidence(record):
    proof, rules, req = record.matching, record.evidence, record.request
    if _redacted(req.path) and "reviewed" not in rules:
        raise ValueError("trace_request_evidence_missing")
    if proof and proof.request_key is not None:
        if "digest" not in rules:
            raise ValueError("trace_request_evidence_version")
        return proof
    if "digest" in rules or _redacted(req.body):
        raise ValueError("trace_request_evidence_missing: re-record this channel")


def validate_compat_body(protocol, body):
    if protocol != "openai-embeddings":
        return
    if not isinstance(body, dict) or not isinstance(body.get("input"), (list, str)):
        raise ValueError("trace_compat_input_missing")
    if body["input"] == "[REDACTED]" or any(_redacted(body.get(k)) for k in ("model", "encoding_format", "dimensions")):
        raise ValueError("trace_compat_fields_redacted")


def matching_key(
    request: ProviderRequest,
    mode: MatchMode,
    scope: TraceScope,
    order_scope: Literal["global", "session", "user", "fingerprint"] = "fingerprint",
) -> str:
    body = request.body if isinstance(request.body, dict) else request.body
    if mode == "compat":
        inputs = body.get("input", []) if isinstance(body, dict) else []
        input_count = len(inputs) if isinstance(inputs, list) else 1
        return _digest(
            {
                "path": request.path,
                "input_count": input_count,
                "model": body.get("model") if isinstance(body, dict) else None,
                "encoding_format": body.get("encoding_format") if isinstance(body, dict) else None,
                "dimensions": body.get("dimensions") if isinstance(body, dict) else None,
            }
        )
    if mode == "ordered":
        if order_scope == "session":
            return scope.session_id or "missing-session"
        if order_scope == "user":
            return scope.user_id or "missing-user"
        if order_scope == "global":
            return "global"
        fields = {"path": request.path, "body": body}
        if body is None or request.body_sha256:
            # A root redaction may have replaced the opaque body with a marker.
            fields["body"] = None
            fields["body_sha256"] = request.body_sha256 or body_digest(
                base64.b64decode(request.raw_body_base64 or "", validate=True), None, False)
        return _typed(request, _digest(fields))
    normalized_body = dict(body) if isinstance(body, dict) else body
    if mode == "fingerprint" and isinstance(normalized_body, dict):
        normalized_body.pop("stream", None)
    return _typed(request, _digest(
        {
            "method": request.method.upper(),
            "path": request.path,
            "body": normalized_body,
            **({"raw_body": request.raw_body_base64} if body is None and request.raw_body_base64 is not None else {}),
        }
    ))


@dataclass
class _Counters:
    loaded: int
    matched: int = 0
    mismatched: int = 0
    errors: int = 0
    active: int = 0
    queued: int = 0
    peak_active: int = 0


@dataclass
class _QueueEntry:
    record: TraceRecord
    remaining: int


class ReplayMatcher:
    def __init__(
        self,
        *,
        records: Iterable[TraceRecord],
        match_mode: MatchMode,
        copies: int,
        order_scope: Literal["global", "session", "user", "fingerprint"] = "fingerprint",
        identity_policy: str | None = None,
        recorded_order_scope: str | None = None,
    ):
        if identity_policy not in (None, "ogmemory-ids/1", "ogmemory-ids/2") or identity_policy and match_mode != "strict":
            raise ValueError("invalid_identity_policy")
        self._identities = identity.IdentityBindings() if identity_policy else None
        self.match_mode = match_mode
        self.order_scope = order_scope
        self._queues: dict[str, deque[_QueueEntry]] = defaultdict(deque)
        self._buckets, self._identity_index = {}, defaultdict(dict)
        self._legacy_order_keys = set()
        self._json_parsing = {}
        precise_orders = []
        loaded = 0
        for record in records:
            reviewed = reviewed_key(record, self._identities) if self._identities else None
            if reviewed and reviewed != record.matching.identity_key:
                raise ValueError("invalid_metadata_evidence")
            if record.matching and (record.matching.metadata_lines and identity_policy != "ogmemory-ids/2"
                                    or record.matching.metadata_message is not None and not identity_policy):
                raise ValueError("metadata_lines_require_reviewed_policy")
            if match_mode == "ordered" and order_scope in ("session", "user") and _redacted(getattr(record.scope, order_scope + "_id")):
                raise ValueError("trace_order_scope_redacted")
            if match_mode == "compat":
                validate_compat_body(record.protocol, record.request.body)
            proof = strict_evidence(record) if match_mode in ("strict", "fingerprint") else None
            if proof and match_mode == "fingerprint" and proof.fingerprint_key is None:
                raise ValueError("trace_request_evidence_missing")
            ordered_body = match_mode == "ordered" and order_scope == "fingerprint"
            body_mode = ordered_body or match_mode in ("strict", "fingerprint")
            request = record.request
            if body_mode:
                if not proof:
                    request = _body_request(record, ordered_body)
                precise = record.precise_request(recorded_order_scope or order_scope)
                parse_json = _recorded_parser(record, ordered_body, precise)
                if parse_json is not None:
                    target = (request.path, request.representation())
                    if self._json_parsing.setdefault(target, parse_json) != parse_json:
                        kind = "stream" if "json" in target[1][0] else "parameter"
                        mode = "ordered " if ordered_body else ""
                        raise ValueError(f"ambiguous {mode}JSON {kind} formats; re-record this channel")
            if ordered_body:
                # Apply the same projection to text retained by earlier captures.
                request = protect_text(request, parsed_json=parse_json)
            if proof:
                key = _stored(record, proof.request_key if match_mode == "strict" else proof.fingerprint_key)
            else:
                key = matching_key(request, match_mode, record.scope, order_scope)
            if ordered_body:
                if not record.evidence or precise:
                    precise_orders.append(record.request)
                elif _has_float(record.request.body):
                    self._legacy_order_keys.add(key)
            if self._identities is not None and record.protocol != "openai-embeddings":
                if proof and proof.identity_key is None:
                    raise ValueError("trace_request_evidence_missing")
                if not self._queues[key]:
                    self._index(key, record)
            self._queues[key].append(_QueueEntry(record=record, remaining=copies))
            loaded += copies
        # A rounded key shared by both formats cannot safely select either queue.
        if self._legacy_order_keys and any(self._legacy_order_key(req) in self._legacy_order_keys for req in precise_orders):
            raise ValueError("ambiguous ordered fingerprints across trace versions; re-record this channel")
        self._counters = _Counters(loaded=loaded)
        self._lock = Lock()

    def recorded_json_parsing(self, request) -> bool | None:
        if not self._json_parsing:
            return None
        return self._json_parsing.get((request.path, request.representation()))

    def _legacy_order_key(self, request):
        rounded = request.model_copy(update={"body": json.loads(_json(request.body))})
        return matching_key(rounded, self.match_mode, TraceScope(), self.order_scope)

    def _index(self, key, record):
        proof, shape = record.matching, self._identities.shape(record.request)
        bucket = _stored(record, proof.identity_key) if proof and proof.request_key else identity_key(record.request, shape=shape[0])
        self._buckets[key], self._identity_index[bucket][key] = bucket, shape

    def match(
        self,
        request: ProviderRequest,
        scope: TraceScope,
        *,
        hold_active: bool = False,
        json_null: bool = False,
    ) -> TraceRecord | None:
        key = matching_key(request, self.match_mode, scope, self.order_scope)
        if self._legacy_order_keys and key not in self._queues:
            legacy = self._legacy_order_key(request)
            if legacy in self._legacy_order_keys:
                key = legacy
        with self._lock:
            self._counters.active += 1
            self._counters.peak_active = max(
                self._counters.peak_active, self._counters.active
            )
            if (
                self.match_mode == "ordered"
                and self.order_scope == "session"
                and not scope.session_id
            ) or (
                self.match_mode == "ordered"
                and self.order_scope == "user"
                and not scope.user_id
            ):
                self._counters.mismatched += 1
                if not hold_active:
                    self._counters.active -= 1
                return None
            proposal = None
            # Try the original bytes first for older recordings of whitespace-padded JSON null.
            if json_null and request.body is None and request.raw_body_base64 and not self._queues.get(key):
                canonical = request.model_copy(update={"raw_body_base64": base64.b64encode(b"null").decode()})
                key = matching_key(canonical, self.match_mode, scope, self.order_scope)
            queue = self._queues.get(key)
            if self._buckets:
                raw_shape, redacted = self._identities.shape(request), {}
                if queue and key in self._buckets:
                    # A strict digest hit binds even IDs hidden by archive redaction to themselves.
                    proposal = self._identities.propose(request.body, request.body, raw_shape, raw_shape)
                    if proposal is None:
                        queue = None
                if not queue and request.body is not None:
                    matches, bucket = [], identity_key(request, shape=raw_shape[0])
                    for candidate_key, expected_shape in self._identity_index.get(bucket, {}).items():
                        record = self._queues[candidate_key][0].record
                        if record.request.path != redact_json(request.path) or record.request.method.upper() != request.method.upper():
                            continue
                        actual_body, actual_shape = request.body, raw_shape
                        if record.matching and record.matching.request_key:
                            legacy, pointers = "precise" not in record.evidence, record.matching.redact_json_pointers
                            if (legacy, pointers) not in redacted:
                                body = redact_json(json.loads(_json(request.body)) if legacy else request.body, pointers)
                                projected = request.model_copy(update={"body": body})
                                redacted[legacy, pointers] = (body, self._identities.shape(projected))
                            actual_body, actual_shape = redacted[legacy, pointers]
                        if raw_shape[1] != actual_shape[1]:
                            continue  # Redaction must not hide any identity occurrence used by this match.
                        candidate = self._identities.propose(record.request.body, actual_body, expected_shape, actual_shape)
                        if candidate is not None:
                            matches.append((candidate_key, candidate))
                            if len(matches) == 2:
                                break  # Ambiguous even if both mappings are reversible.
                    if len(matches) == 1:
                        key, proposal = matches[0]
                        queue = self._queues[key]
            if queue:
                entry = queue[0]
                record = entry.record
                if proposal is not None:
                    self._identities.commit(proposal)
                    record = record.model_copy(update={"response": self._identities.response(record.response)})
                entry.remaining -= 1
                if entry.remaining == 0:
                    queue.popleft()
                    if key in self._buckets and (not queue or queue[0].record.request.body != entry.record.request.body
                            or queue[0].record.matching != entry.record.matching):
                        del self._identity_index[self._buckets.pop(key)][key]
                        if queue:
                            self._index(key, queue[0].record)
            else:
                record = None
            if record is None:
                self._counters.mismatched += 1
            else:
                self._counters.matched += 1
            if not hold_active:
                self._counters.active -= 1
            return record

    def finish_request(self) -> None:
        with self._lock:
            self._counters.active = max(0, self._counters.active - 1)

    def record_error(self) -> None:
        with self._lock:
            self._counters.errors += 1

    def snapshot(self) -> TraceCounterSnapshot:
        with self._lock:
            remaining = self._counters.loaded - self._counters.matched
            return TraceCounterSnapshot(
                loaded=self._counters.loaded,
                matched=self._counters.matched,
                mismatched=self._counters.mismatched,
                remaining=remaining,
                errors=self._counters.errors,
                active=self._counters.active,
                queued=self._counters.queued,
                peak_active=self._counters.peak_active,
            )
