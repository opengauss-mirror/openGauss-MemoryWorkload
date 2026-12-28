from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
import base64
import hashlib
import json
from threading import Lock
from typing import Iterable, Literal

from memory_bench_platform.protocol import TraceCounterSnapshot

from . import identity
from .json_codec import canonical_json
from .protocol import ProviderRequest, TraceMatching, TraceRecord, TraceScope, content_encoding, header_value, single_json
from .redaction import redact_json


MatchMode = Literal["strict", "fingerprint", "compat", "ordered"]
_MISSING = "trace_request_evidence_missing: re-record this channel"


@dataclass(frozen=True)
class _LegacyFraming:
    unencoded: bool
    chunked: bool
    content_length: int | None
    invalid_length: bool = False


def _digest(value: object) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _typed(request: ProviderRequest, digest: str) -> str:
    media, params, encoding = request.representation()
    digest = _digest([media, digest])
    if params:
        digest = _digest([digest, params])
    return _digest(["content-encoding", encoding, digest]) if encoding else digest


def identity_key(request: ProviderRequest, layout=None, *, shape: str | None = None) -> str:
    canonical = shape if shape is not None else identity.shape_of(request.body, layout).canonical
    return _typed(request, _digest({"method": request.method.upper(), "path": request.path, "shape": canonical}))


def reviewed_key(record: TraceRecord, bindings=None) -> str | None:
    layout = (bindings or identity.IdentityBindings()).register(record)
    if layout and record.evidence_version == 2:
        if matching_key(record.request, "strict", record.scope) != record.matching.request_key:
            raise ValueError("metadata_requires_original_request")
        return identity_key(record.request, layout)
    return None


def _redacted(value: object) -> bool:
    children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return "[REDACTED]" in value if isinstance(value, str) else any(map(_redacted, children))


def _has_float(value: object) -> bool:
    children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return isinstance(value, float) or any(map(_has_float, children))


def body_digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def protect_text(request: ProviderRequest, *, unparsed_text: bool) -> ProviderRequest:
    """Keep unparsed JSON out of the archive without changing strict matching."""
    if not unparsed_text or request.body_sha256 or not isinstance(request.body, str):
        return request
    content_type = request.content_type.lower()
    if "json" in content_type.partition(";")[0]:
        return request
    if "json" not in content_type and not request.body.lstrip("\ufeff\x00 \t\r\n").startswith(("{", "[")):
        return request
    return request.model_copy(update={"body": None, "body_sha256": body_digest(request.body.encode())})


def _legacy_framing(req: ProviderRequest) -> _LegacyFraming:
    unencoded = content_encoding(req.headers) in ("", "identity")
    chunked = header_value(req.headers, "transfer-encoding") is not None
    raw_length = header_value(req.headers, "content-length")
    if raw_length is None:
        return _LegacyFraming(unencoded, chunked, None)
    stripped = raw_length.strip()
    valid = stripped.isascii() and stripped.isdigit()
    return _LegacyFraming(unencoded, chunked, int(stripped) if valid else None, not valid)


def _legacy_parameter_text(req: ProviderRequest) -> bool:
    # Legacy parsers also stored failed JSON parses as UTF-8 strings. Only
    # trust wire length for unencoded, unredacted bodies with known framing.
    framing = _legacy_framing(req)
    if framing.unencoded and not framing.chunked and framing.content_length is not None and not _redacted(req.body):
        text_size = len(req.body.encode())
        # A quoted value needs two quotes in UTF-8, UTF-16 or UTF-32.
        quoted_min = min(text_size + 2, len(req.body.encode("utf-16-le")) + 4)
        if framing.content_length == text_size and framing.content_length < quoted_min:
            return True
        if framing.content_length != text_size and framing.content_length >= quoted_min:
            return False
    raise ValueError(_MISSING)


def _body_request(record: TraceRecord, ordered: bool) -> ProviderRequest:
    """Recover old byte evidence only when the archived representation is unambiguous."""
    req = record.request
    if ordered and record.evidence_version == 2:
        if req.body is None and not req.body_sha256:
            raise ValueError(_MISSING)
        return req
    if req.body is None:
        if req.raw_body_base64 is not None:
            return req
        media, framing = req.representation()[0], _legacy_framing(req)
        if (framing.unencoded and not framing.chunked and not framing.invalid_length
                and framing.content_length in (None, 0) and (ordered or not single_json(media))):
            return req.model_copy(update={"body_sha256": body_digest(b"")}) if ordered else req
        raise ValueError(_MISSING)
    media = req.representation()[0]
    if "json" not in media:
        if "json" in req.content_type.lower() and isinstance(req.body, str) and _legacy_parameter_text(req):
            return req.model_copy(update={"body": None, "raw_body_base64": base64.b64encode(req.body.encode()).decode()})
        return req
    if single_json(media):
        if isinstance(req.body, str):  # A /1 JSON string may have been unparseable, unquoted text.
            raise ValueError(_MISSING)
        return req
    if not isinstance(req.body, str):
        if ordered:
            return req
        raise ValueError(_MISSING)  # Parsed single values lost the original stream bytes.
    lines = [line for line in req.body.split("\n") if line.strip()]
    if len(lines) < 2 or _redacted(req.body):
        raise ValueError(_MISSING)
    try:
        for line in lines:
            json.loads(line)
    except ValueError as exc:
        raise ValueError(_MISSING) from exc
    raw, framing = req.body.encode(), _legacy_framing(req)
    if framing.unencoded and (framing.invalid_length or (framing.content_length is not None and framing.content_length != len(raw))):
        raise ValueError(_MISSING)
    return req.model_copy(update={"body": None, "raw_body_base64": base64.b64encode(raw).decode()})


def _recorded_parser(record: TraceRecord, ordered: bool, precise: bool) -> bool | None:
    req = record.request
    if "json" not in req.content_type.lower():
        return None
    media = req.representation()[0]
    if "json" in media:
        return None if not ordered or single_json(media) else not precise
    if record.evidence_version == 2:
        return ordered and record.matching.mode not in ("strict", "fingerprint")
    return True


def strict_evidence(record: TraceRecord) -> TraceMatching | None:
    proof, req = record.matching, record.request
    if record.evidence_version == 2:
        if proof.request_key is None:
            raise ValueError(_MISSING)
        return proof
    if _redacted(req.path):
        raise ValueError("trace_request_evidence_missing")
    if proof and proof.request_key is not None:
        raise ValueError("trace_request_evidence_version")
    if _redacted(req.body):
        raise ValueError(_MISSING)
    return None


def validate_compat_body(protocol: str, body: object) -> None:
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
    body = request.body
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
        if order_scope in ("session", "user"):
            return getattr(scope, order_scope + "_id") or f"missing-{order_scope}"
        if order_scope == "global":
            return "global"
        fields = {"path": request.path, "body": body}
        if body is None or request.body_sha256:
            # A root redaction may have replaced the opaque body with a marker.
            fields["body"] = None
            fields["body_sha256"] = request.body_sha256 or body_digest(
                base64.b64decode(request.raw_body_base64 or "", validate=True)
            )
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
        if identity_policy not in (None, "ogmemory-ids/1", "ogmemory-ids/2") or (identity_policy and match_mode != "strict"):
            raise ValueError("invalid_identity_policy")
        self._identities = identity.IdentityBindings() if identity_policy else None
        self._identity_policy, self.match_mode, self.order_scope = identity_policy, match_mode, order_scope
        self._queues: dict[str, deque[_QueueEntry]] = defaultdict(deque)
        self._buckets, self._identity_index = {}, defaultdict(dict)
        self._legacy_order_keys, self._json_parsing = set(), {}
        precise_orders, loaded = [], 0
        for record in records:
            key, proof = self._prepare_record(record, recorded_order_scope, precise_orders)
            if self._identities is not None and record.protocol != "openai-embeddings":
                if proof and proof.identity_key is None:
                    raise ValueError("trace_request_evidence_missing")
                if not self._queues[key]:
                    self._index(key, record)
            self._queues[key].append(_QueueEntry(record=record, remaining=copies))
            loaded += copies
        if self._legacy_order_keys and any(self._legacy_order_key(req) in self._legacy_order_keys for req in precise_orders):
            raise ValueError("ambiguous ordered fingerprints across trace versions; re-record this channel")
        self._counters = _Counters(loaded=loaded)
        self._lock = Lock()

    def _prepare_record(self, record: TraceRecord, recorded_order_scope: str | None, precise_orders: list[ProviderRequest]):
        reviewed = reviewed_key(record, self._identities) if self._identities else None
        if reviewed and reviewed != record.matching.identity_key:
            raise ValueError("invalid_metadata_evidence")
        if record.matching and ((record.matching.metadata_lines and self._identity_policy != "ogmemory-ids/2")
                                or (record.matching.metadata_message is not None and not self._identity_policy)):
            raise ValueError("metadata_lines_require_reviewed_policy")
        if self.match_mode == "ordered" and self.order_scope in ("session", "user") and _redacted(getattr(record.scope, self.order_scope + "_id")):
            raise ValueError("trace_order_scope_redacted")
        if self.match_mode == "compat":
            validate_compat_body(record.protocol, record.request.body)
        proof = strict_evidence(record) if self.match_mode in ("strict", "fingerprint") else None
        if proof and self.match_mode == "fingerprint" and proof.fingerprint_key is None:
            raise ValueError("trace_request_evidence_missing")
        ordered_body = self.match_mode == "ordered" and self.order_scope == "fingerprint"
        request, precise, parse_json = record.request, False, None
        if ordered_body or self.match_mode in ("strict", "fingerprint"):
            request = request if proof else _body_request(record, ordered_body)
            precise = record.precise_request(recorded_order_scope or self.order_scope)
            parse_json = _recorded_parser(record, ordered_body, precise)
            if parse_json is not None and self._json_parsing.setdefault((request.path, request.representation()), parse_json) != parse_json:
                kind = "stream" if "json" in request.representation()[0] else "parameter"
                raise ValueError(f"ambiguous {'ordered ' if ordered_body else ''}JSON {kind} formats; re-record this channel")
        if ordered_body:
            request = protect_text(request, unparsed_text=(parse_json is not True))
        key = (proof.request_key if self.match_mode == "strict" else proof.fingerprint_key) if proof else matching_key(request, self.match_mode, record.scope, self.order_scope)
        if ordered_body:
            (precise_orders.append(request) if precise or not _has_float(record.request.body) else self._legacy_order_keys.add(key))
        return key, proof

    def recorded_json_parsing(self, request: ProviderRequest) -> bool | None:
        return self._json_parsing.get((request.path, request.representation())) if self._json_parsing else None

    def _legacy_order_key(self, request: ProviderRequest) -> str:
        rounded = request.model_copy(update={"body": json.loads(canonical_json(request.body))})
        return matching_key(rounded, self.match_mode, TraceScope(), self.order_scope)

    def _index(self, key: str, record: TraceRecord) -> None:
        proof, shape = record.matching, self._identities.shape(record.request)
        bucket = proof.identity_key if proof and proof.request_key else identity_key(record.request, shape=shape.canonical)
        self._buckets[key], self._identity_index[bucket][key] = bucket, shape

    def _match_identity(self, request: ProviderRequest, key: str, queue: deque[_QueueEntry] | None):
        raw_shape = self._identities.shape(request)
        if queue and key in self._buckets:
            # A strict digest hit binds even IDs hidden by archive redaction to themselves.
            if (proposal := self._identities.propose(request.body, request.body, raw_shape, raw_shape)) is not None:
                return key, queue, proposal
            queue = None
        if queue or request.body is None:
            return key, queue, None
        matches, redacted, bucket = [], {}, identity_key(request, shape=raw_shape.canonical)
        for candidate_key, expected_shape in self._identity_index.get(bucket, {}).items():
            record = self._queues[candidate_key][0].record
            if record.request.path != redact_json(request.path) or record.request.method.upper() != request.method.upper():
                continue
            actual_body, actual_shape = request.body, raw_shape
            if record.matching and record.matching.request_key:
                pointers = record.matching.redact_json_pointers
                if pointers not in redacted:
                    body = redact_json(request.body, pointers)
                    redacted[pointers] = (body, self._identities.shape(request.model_copy(update={"body": body})))
                actual_body, actual_shape = redacted[pointers]
            if raw_shape.tokens != actual_shape.tokens:
                continue  # Redaction must not hide any identity occurrence used by this match.
            if (candidate := self._identities.propose(record.request.body, actual_body, expected_shape, actual_shape)) is not None:
                matches.append((candidate_key, candidate))
                if len(matches) == 2:
                    break  # Ambiguous even if both mappings are reversible.
        return (matches[0][0], self._queues[matches[0][0]], matches[0][1]) if len(matches) == 1 else (key, None, None)

    def match(
        self,
        request: ProviderRequest,
        scope: TraceScope,
        *,
        hold_active: bool = False,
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
            queue, proposal = self._queues.get(key), None
            if self._buckets:
                key, queue, proposal = self._match_identity(request, key, queue)
            record = self._consume_queue(key, queue, proposal) if queue else None
            if record is None:
                self._counters.mismatched += 1
            else:
                self._counters.matched += 1
            if not hold_active:
                self._counters.active -= 1
            return record

    def _consume_queue(self, key: str, queue: deque[_QueueEntry], proposal) -> TraceRecord:
        entry = queue[0]
        record = entry.record
        if proposal is not None:
            self._identities.commit(proposal)
            record = record.model_copy(update={"response": self._identities.response(record.response)})
        entry.remaining -= 1
        if entry.remaining == 0:
            queue.popleft()
            if key in self._buckets and (
                not queue or queue[0].record.request.body != entry.record.request.body
                or queue[0].record.matching != entry.record.matching
            ):
                del self._identity_index[self._buckets.pop(key)][key]
                if queue:
                    self._index(key, queue[0].record)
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
