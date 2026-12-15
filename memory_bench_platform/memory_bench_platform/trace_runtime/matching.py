from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
import hashlib
import json
from threading import Lock
from typing import Iterable, Literal

from memory_bench_platform.protocol import TraceCounterSnapshot

from .protocol import ProviderRequest, TraceRecord, TraceScope
from .identity import IdentityBindings
from . import identity
from .redaction import redact_json


MatchMode = Literal["strict", "fingerprint", "compat", "ordered"]


def _digest(value: object) -> str:
    canonical = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


def identity_key(request: ProviderRequest) -> str:
    return _digest({"method": request.method.upper(), "path": request.path,
                    "shape": identity._shape(request.body)[0]})


def _redacted(value):
    if isinstance(value, str):
        return "[REDACTED]" in value
    if isinstance(value, dict):
        return any(_redacted(v) for v in value.values())
    return isinstance(value, list) and any(_redacted(v) for v in value)


def strict_evidence(record):
    proof = record.matching
    versions = (record.protocol + "/2", record.protocol + "/3")
    if _redacted(record.request.path) and (not proof or proof.key_version != versions[1]):
        raise ValueError("trace_request_evidence_missing")
    if proof and proof.request_key is not None:
        if proof.key_version not in versions:
            raise ValueError("trace_request_evidence_version")
        return proof
    if ((proof and proof.key_version in versions) or _redacted(record.request.body)
            or record.request.body is None and record.request.raw_body_base64 is None):
        raise ValueError("trace_request_evidence_missing")
    return None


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
        return _digest({"path": request.path, "body": body})
    normalized_body = dict(body) if isinstance(body, dict) else body
    if mode == "fingerprint" and isinstance(normalized_body, dict):
        normalized_body.pop("stream", None)
    return _digest(
        {
            "method": request.method.upper(),
            "path": request.path,
            "body": normalized_body,
            **({"raw_body": request.raw_body_base64} if mode in ("strict", "fingerprint") and body is None
               and request.raw_body_base64 is not None else {}),
        }
    )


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
    ):
        if identity_policy not in (None, "ogmemory-ids/1", "ogmemory-ids/2") or identity_policy and match_mode != "strict":
            raise ValueError("invalid_identity_policy")
        self._identities = IdentityBindings() if identity_policy else None
        self.match_mode = match_mode
        self.order_scope = order_scope
        self._queues: dict[str, deque[_QueueEntry]] = defaultdict(deque)
        self._identity_shapes = {}
        self._identity_index = defaultdict(set)
        loaded = 0
        for record in records:
            if self._identities is not None:
                self._identities.register(record)
            if record.matching and (record.matching.metadata_lines and identity_policy != "ogmemory-ids/2"
                                    or record.matching.metadata_message is not None and not identity_policy):
                raise ValueError("metadata_lines_require_reviewed_policy")
            if match_mode == "ordered" and order_scope in ("session", "user") and _redacted(
                    getattr(record.scope, order_scope + "_id")):
                raise ValueError("trace_order_scope_redacted")
            proof = strict_evidence(record) if match_mode in ("strict", "fingerprint") else None
            if proof and match_mode == "fingerprint" and proof.fingerprint_key is None:
                raise ValueError("trace_request_evidence_missing")
            key = (proof.request_key if match_mode == "strict" else proof.fingerprint_key) if proof else matching_key(record.request, match_mode, record.scope, order_scope)
            if self._identities is not None and record.protocol != "openai-embeddings" and key not in self._identity_shapes:
                if proof and proof.identity_key is None:
                    raise ValueError("trace_request_evidence_missing")
                shape = self._identities.shape(record.request.body)
                self._identity_shapes[key] = shape
                self._identity_index[self._bucket(record, shape)].add(key)
            self._queues[key].append(_QueueEntry(record=record, remaining=copies))
            loaded += copies
        self._counters = _Counters(loaded=loaded)
        self._lock = Lock()

    @staticmethod
    def _bucket(record, shape):
        proof = record.matching
        return (record.request.method.upper(), record.request.path,
                proof.identity_key if proof and proof.request_key else shape[0])

    def match(
        self,
        request: ProviderRequest,
        scope: TraceScope,
        *,
        hold_active: bool = False,
    ) -> TraceRecord | None:
        key = matching_key(request, self.match_mode, scope, self.order_scope)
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
            queue = self._queues.get(key)
            queue_key = key
            if self._identities is not None:
                actual_shapes = {}
                def actual_for(record):
                    proof = record.matching
                    pointers = proof.redact_json_pointers if proof and proof.request_key else ()
                    cache_key = (bool(proof and proof.request_key), pointers)
                    if cache_key not in actual_shapes:
                        body = redact_json(request.body, pointers) if proof and proof.request_key else request.body
                        actual_shapes[cache_key] = (body, self._identities.shape(body))
                    return actual_shapes[cache_key]
                if queue and queue[0].record.protocol != "openai-embeddings":
                    proof = queue[0].record.matching
                    if proof and proof.request_key:
                        # The raw digest proves this exact request; hidden IDs still need self-bindings.
                        raw_shape = self._identities.shape(request.body)
                        actual_shapes[(False, ())] = (request.body, raw_shape)
                        proposal = self._identities.propose_prepared(request.body, request.body, raw_shape, raw_shape)
                    else:
                        actual_body, actual_shape = actual_for(queue[0].record)
                        proposal = self._identities.propose_prepared(
                            queue[0].record.request.body, actual_body, self._identity_shapes[key], actual_shape)
                    if proposal is None:
                        queue = None
                if not queue and self._identity_index and request.body is not None:
                    raw_shape = self._identities.shape(request.body) if (False, ()) not in actual_shapes else actual_shapes[(False, ())][1]
                    actual_shapes[(False, ())] = (request.body, raw_shape)
                    evidence_key = _digest({"method": request.method.upper(), "path": request.path, "shape": raw_shape[0]})
                    matches = []
                    # The bucket prefix is public. The evidence key above binds the raw target.
                    prefix = (request.method.upper(), redact_json(request.path))
                    candidates_keys = (self._identity_index.get((*prefix, raw_shape[0]), set())
                                       | self._identity_index.get((*prefix, evidence_key), set()))
                    for candidate_key in candidates_keys:
                        candidates = self._queues[candidate_key]
                        expected = candidates[0].record.request
                        actual_body, actual_shape = actual_for(candidates[0].record)
                        if raw_shape[1] != actual_shape[1]:
                            continue  # Redaction must not hide any identity occurrence used by this match.
                        candidate = self._identities.propose_prepared(
                            expected.body, actual_body, self._identity_shapes[candidate_key], actual_shape)
                        if candidate is not None:
                            matches.append((candidate_key, candidate))
                            if len(matches) == 2:
                                break
                    # A reversible mapping alone cannot identify one of several responses.
                    if len(matches) == 1:
                        queue_key, proposal = matches[0]
                        queue = self._queues[queue_key]
            if queue:
                entry = queue[0]
                record = entry.record
                if proposal is not None:
                    self._identities.commit(proposal)
                    record = record.model_copy(update={"response": self._identities.response(record.response)})
                entry.remaining -= 1
                if entry.remaining == 0:
                    queue.popleft()
                    if queue_key in self._identity_shapes and (not queue or queue[0].record.request.body != entry.record.request.body
                            or queue[0].record.matching != entry.record.matching):
                        shape = self._identity_shapes.pop(queue_key)
                        bucket = self._bucket(entry.record, shape)
                        self._identity_index[bucket].remove(queue_key)
                        if not self._identity_index[bucket]:
                            del self._identity_index[bucket]
                        if queue:
                            shape = self._identities.shape(queue[0].record.request.body)
                            self._identity_shapes[queue_key] = shape
                            self._identity_index[self._bucket(queue[0].record, shape)].add(queue_key)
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
