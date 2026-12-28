from __future__ import annotations

import base64
from email.message import Message
from typing import Any, Literal

from pydantic import BaseModel, Field, StrictInt
from .json_codec import canonical_json


class TraceScope(BaseModel):
    run_id: str | None = None
    case_id: str | None = None
    step_id: str | None = None
    user_id: str | None = None
    session_id: str | None = None
    request_id: str | None = None


def header_value(headers: dict[str, str], name: str, default: str | None = None) -> str | None:
    target = name.lower()
    return next((v for k, v in headers.items() if k.lower() == target), default)


def representation_headers(headers: dict[str, str]) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items() if k.lower() in ("content-type", "content-encoding")}


def content_encoding(headers: dict[str, str]) -> str:
    return (header_value(headers, "content-encoding", "") or "").strip().lower()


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

    def body_bytes(self) -> bytes:
        if self.raw_body_base64 is not None:
            return base64.b64decode(self.raw_body_base64)
        if isinstance(self.body, str):
            return self.body.encode("utf-8")
        return canonical_json(self.body, sort_keys=False).encode("utf-8")


class TraceTiming(BaseModel):
    started_at: str
    upstream_duration_ms: float = Field(ge=0, allow_inf_nan=False)


KEY_VERSION = "2"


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
    def evidence_version(self) -> int:
        protocol, _, version = self.matching.key_version.rpartition("/") if self.matching else ("", "", "")
        return int(version) if protocol == self.protocol and version in ("1", "2") else 0

    def precise_request(self, order_scope: str) -> bool:
        if self.evidence_version < 2:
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
