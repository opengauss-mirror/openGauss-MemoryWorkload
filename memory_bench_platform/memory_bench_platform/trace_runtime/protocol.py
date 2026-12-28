from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
from email.message import Message
from typing import Any, Literal

from pydantic import BaseModel, Field, StrictInt
from .json_codec import canonical_json


_ORDER_SCOPE_FIELDS = {"session": "session_id", "user": "user_id"}


class TraceScope(BaseModel):
    run_id: str | None = None
    case_id: str | None = None
    step_id: str | None = None
    user_id: str | None = None
    session_id: str | None = None
    request_id: str | None = None

    @classmethod
    def requires_order_scope_id(cls, order_scope: str) -> bool:
        return order_scope in _ORDER_SCOPE_FIELDS

    def order_value(self, order_scope: str) -> str | None:
        field = _ORDER_SCOPE_FIELDS.get(order_scope)
        return getattr(self, field) if field else None


def header_value(headers: dict[str, str], name: str, default: str | None = None) -> str | None:
    target = name.lower()
    return next((v for k, v in headers.items() if k.lower() == target), default)


def representation_headers(headers: dict[str, str]) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items() if k.lower() in ("content-type", "content-encoding")}


def content_encoding(headers: dict[str, str]) -> str:
    return (header_value(headers, "content-encoding", "") or "").strip().lower()


def media_type(content_type: str | None) -> str:
    return (content_type or "").partition(";")[0].strip().lower()


def single_json(media: str) -> bool:
    return media.endswith(("/json", "/x-json", "+json"))


def _media_parameters(content_type, media, suffix):
    if not suffix:
        return ()
    # Do not let MIME continuation syntax merge distinct HTTP parameters.
    if "*" in suffix:
        return suffix
    message = Message()
    message["Content-Type"] = content_type
    params = [(k, v.lower() if k == "charset" else v) for k, v in message.get_params()[1:]]
    if single_json(media) and sum(k == "charset" for k, _ in params) == 1:
        params = [pair for pair in params if pair != ("charset", "utf-8")]
    return tuple(sorted(params, key=lambda pair: pair[0]))


class ProviderRequest(BaseModel):
    method: str
    path: str
    headers: dict[str, str] = Field(default_factory=dict)
    body: Any = None
    raw_body_base64: str | None = None
    body_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @property
    def content_type(self) -> str:
        return header_value(self.headers, "content-type", "") or ""

    @property
    def media_type(self) -> str:
        return media_type(self.content_type)

    def representation(self):
        content_type = self.content_type
        media, _, suffix = content_type.partition(";")
        media = media.strip().lower()
        return media, _media_parameters(content_type, media, suffix), content_encoding(self.headers)


class TraceStreamFrame(BaseModel):
    ordinal: int = Field(gt=0)
    raw_base64: str
    event: str | None = None
    data: Any = None

    def body_bytes(self) -> bytes:
        return base64.b64decode(self.raw_base64)


class ProviderResponse(BaseModel):
    status: int
    headers: dict[str, str] = Field(default_factory=dict)
    body: Any = None
    raw_body_base64: str | None = None
    stream_frames: list[TraceStreamFrame] = Field(default_factory=list)

    @classmethod
    def from_stream_frames(cls, *, status: int, headers: dict[str, str], frames: list[TraceStreamFrame], body: Any = None) -> "ProviderResponse":
        raw = b"".join(frame.body_bytes() for frame in frames)
        return cls(status=status, headers=headers, body=body, raw_body_base64=base64.b64encode(raw).decode("ascii"), stream_frames=frames)

    def body_bytes(self) -> bytes:
        if self.raw_body_base64 is not None:
            return base64.b64decode(self.raw_body_base64)
        if self.stream_frames:
            return b"".join(frame.body_bytes() for frame in self.stream_frames)
        if isinstance(self.body, str):
            return self.body.encode("utf-8")
        return canonical_json(self.body, sort_keys=False).encode("utf-8")

    def transform_raw(self, transform: Callable[[list[bytes]], list[bytes]]) -> "ProviderResponse":
        if self.stream_frames:
            restored = transform([frame.body_bytes() for frame in self.stream_frames])
            frames = [TraceStreamFrame(ordinal=f.ordinal, raw_base64=base64.b64encode(raw).decode("ascii"))
                      for f, raw in zip(self.stream_frames, restored, strict=True)]
            return self.from_stream_frames(status=self.status, headers=self.headers, frames=frames)
        (body,) = transform([self.body_bytes()])
        return ProviderResponse(status=self.status, headers=self.headers, raw_body_base64=base64.b64encode(body).decode("ascii"))


class TraceTiming(BaseModel):
    started_at: str
    upstream_duration_ms: float = Field(ge=0, allow_inf_nan=False)


@dataclass(frozen=True)
class EvidenceRules:
    allows_metadata: bool = False
    stored_request_key: bool = False
    identity_key: bool = False
    precise_body: bool = False


CURRENT_KEY_VERSION = "2"
_UNKNOWN_EVIDENCE_RULES = EvidenceRules()
_EVIDENCE_RULES = {
    "1": EvidenceRules(allows_metadata=True),
    "2": EvidenceRules(allows_metadata=True, stored_request_key=True, identity_key=True, precise_body=True),
}


class TraceMatching(BaseModel):
    mode: Literal["strict", "fingerprint", "compat", "ordered"]
    key_version: str
    key: str
    request_key: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    fingerprint_key: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    identity_key: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    redact_json_pointers: tuple[str, ...] = ()
    # Trusted recording annotation, never derived from an incoming prompt.
    metadata_message: StrictInt | None = None
    metadata_lines: tuple[StrictInt, ...] = ()


class TraceRedaction(BaseModel):
    policy: str = "default/1"
    applied: bool = True


class TraceRecord(BaseModel):
    schema_version: Literal["trace-record/1"] = "trace-record/1"
    trace_id: str
    ordinal: int = Field(gt=0)
    channel: str
    protocol: str
    scope: TraceScope
    request: ProviderRequest
    response: ProviderResponse
    timing: TraceTiming
    matching: TraceMatching | None = None
    redaction: TraceRedaction = Field(default_factory=TraceRedaction)

    @property
    def evidence_rules(self) -> EvidenceRules:
        protocol, _, version = self.matching.key_version.rpartition("/") if self.matching else ("", "", "")
        return _EVIDENCE_RULES.get(version, _UNKNOWN_EVIDENCE_RULES) if protocol == self.protocol else _UNKNOWN_EVIDENCE_RULES

    def precise_request(self, order_scope: str) -> bool:
        if not self.evidence_rules.precise_body:
            return False
        return order_scope == "fingerprint" if self.matching.mode == "ordered" else self.matching.mode in ("strict", "fingerprint")


class TraceBundleChannel(BaseModel):
    protocol: str
    records: str
    record_count: int = Field(ge=0)
    sha256: str
    match_mode: Literal["strict", "fingerprint", "compat", "ordered"]
    order_scope: Literal["global", "session", "user", "fingerprint"]


class TraceBundleManifest(BaseModel):
    schema_version: Literal["trace-bundle/1"] = "trace-bundle/1"
    bundle_id: str
    profile_id: str
    created_at: str
    source_run_id: str | None = None
    workload: dict[str, Any] = Field(default_factory=dict)
    channels: dict[str, TraceBundleChannel]
    producer: dict[str, Any] = Field(default_factory=dict)
    redaction_policy: str = "default/1"
