from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class MeanReduction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    group_by: list[Literal["sample", "category"]]
    operation: Literal["mean"]

    @model_validator(mode="after")
    def unique_groups(self):
        if len(set(self.group_by)) != len(self.group_by):
            raise ValueError("duplicate aggregation group")
        return self


class QualityAggregation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")
    version: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")
    reductions: list[MeanReduction] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def ordered_means(self):
        previous = {"sample", "category", "score"}
        for reduction in self.reductions:
            current = set(reduction.group_by)
            if not current < previous:
                raise ValueError("aggregation must remove grouping dimensions")
            previous = current
        if previous:
            raise ValueError("aggregation must end with a global mean")
        return self


class VersionTarget(BaseModel):
    name: str
    scope: Literal[
        "system_under_test",
        "benchmark_tooling",
        "runtime_dependency",
        "memory_backend",
    ]
    version_source: Literal[
        "upstream_release_tag",
        "runtime_observed_only",
    ] = "upstream_release_tag"
    upstream: str | None = None
    required: bool = True
    record_runtime_version: bool = True
    notes: str | None = None

    @model_validator(mode="after")
    def require_upstream_for_release_tag_resolution(self) -> "VersionTarget":
        if self.version_source == "upstream_release_tag" and not self.upstream:
            raise ValueError(
                "targets using upstream_release_tag must declare upstream explicitly"
            )
        return self


class VersionPolicy(BaseModel):
    default_selection: Literal["latest_official_release_tag"] = "latest_official_release_tag"
    resolution_order: list[str] = Field(
        default_factory=lambda: [
            "user_specified_official_version",
            "latest_official_release_tag",
            "verified_fallback_release_tag",
            "historical_repro_release_tag",
        ]
    )
    allowed_overrides: list[str] = Field(
        default_factory=lambda: [
            "user_specified_official_version",
            "verified_fallback_release_tag",
            "historical_repro_release_tag",
        ]
    )
    disallowed_defaults: list[str] = Field(
        default_factory=lambda: [
            "dirty_worktree",
            "dev_build",
            "non_tag_commit",
        ]
    )
    targets: list[VersionTarget] = Field(min_length=1)
    record_runtime_version: bool = True
    notes: str | None = None

    @model_validator(mode="after")
    def require_latest_tag_in_resolution_order(self) -> "VersionPolicy":
        if "latest_official_release_tag" not in self.resolution_order:
            raise ValueError(
                "version_policy.resolution_order must include latest_official_release_tag"
            )
        return self


class EntryPoints(BaseModel):
    case_builder: str | None = None
    scenario_builder: str | None = None
    task_builder: str | None = None
    scorer: str | None = None
    validator: str | None = None
    healthcheck: str | None = None
    launcher: str | None = None
    runner: str | None = None
    collector: str | None = None
    teardown: str | None = None
    server: str | None = None
    importer: str | None = None
    deployer: str | None = None


class SmokeEntryPoints(BaseModel):
    probe_builder: str
    validator: str
    reporter: str


class BenchmarkManifest(BaseModel):
    kind: Literal["benchmark"] = "benchmark"
    id: str
    version: str
    entry: EntryPoints
    version_policy: VersionPolicy
    dataset: dict[str, Any] = Field(default_factory=dict)
    execution: dict[str, Any] = Field(default_factory=dict)
    answering: dict[str, Any] = Field(default_factory=dict)
    judging: dict[str, Any] = Field(default_factory=dict)
    requirements: dict[str, Any] = Field(default_factory=dict)
    evaluation: dict[str, Any] = Field(default_factory=dict)
    integration: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_quality_aggregation(self):
        if "aggregation" in self.evaluation:
            QualityAggregation.model_validate(self.evaluation["aggregation"])
            if (self.evaluation.get("capability") != "scored"
                    or self.evaluation.get("score_kind") not in ("binary", "continuous")
                    or not isinstance(self.evaluation.get("primary_metric"), str)
                    or not self.evaluation["primary_metric"]):
                raise ValueError("aggregation requires an explicit scored quality contract")
        return self

    @model_validator(mode="before")
    @classmethod
    def require_explicit_version_policy(cls, data: Any) -> Any:
        if isinstance(data, dict) and "version_policy" not in data:
            raise ValueError(
                "benchmark manifest must declare version_policy explicitly; "
                "default software selection should stay machine-readable"
            )
        return data


class AdapterManifest(BaseModel):
    behavior_env: list[str] = Field(default_factory=list)

    @field_validator("behavior_env")
    @classmethod
    def public_names(cls, names):
        for name in names:
            if (not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", name)
                    or re.search(r"KEY|TOKEN$|SECRET|PASSWORD|URL|ENDPOINT|ACCOUNT", name)):
                raise ValueError("invalid behavior environment name")
        return names


class AgentManifest(AdapterManifest):
    kind: Literal["agent"] = "agent"
    id: str
    version: str
    entry: EntryPoints
    version_policy: VersionPolicy
    runtime: dict[str, Any] = Field(default_factory=dict)
    io: dict[str, Any] = Field(default_factory=dict)
    lifecycle: dict[str, Any] = Field(default_factory=dict)
    collection: dict[str, Any] = Field(default_factory=dict)
    integration: dict[str, Any] = Field(default_factory=dict)
    capabilities: dict[str, Any] = Field(default_factory=dict)
    model_dependencies: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def require_explicit_version_policy(cls, data: Any) -> Any:
        if isinstance(data, dict) and "version_policy" not in data:
            raise ValueError(
                "agent manifest must declare version_policy explicitly; "
                "default software selection should stay machine-readable"
            )
        return data

    @model_validator(mode="after")
    def validate_sdk_pin(self):
        policy = self.version_policy
        if "sdk" in self.runtime:
            sdk = self.runtime.get("sdk")
            if (not isinstance(sdk, dict) or not all(isinstance(sdk.get(k), str) and sdk[k].strip()
                                                     for k in ("distribution", "version", "override_env"))
                    or len(policy.targets) != 1 or policy.targets[0].name != self.id
                    or policy.targets[0].version_source != "upstream_release_tag"):
                raise ValueError("Pinned Agent requires a single matching target and runtime.sdk distribution/version/override_env")
        return self


class MemoryManifest(AdapterManifest):
    kind: Literal["memory"] = "memory"
    id: str
    version: str
    version_policy: VersionPolicy
    entry: EntryPoints = Field(default_factory=EntryPoints)
    runtime: dict[str, Any] = Field(default_factory=dict)
    ingest: dict[str, Any] = Field(default_factory=dict)
    recall: dict[str, Any] = Field(default_factory=dict)
    completion: dict[str, Any] = Field(default_factory=dict)
    integration: dict[str, Any] = Field(default_factory=dict)
    capabilities: dict[str, Any] = Field(default_factory=dict)
    model_dependencies: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def require_explicit_version_policy(cls, data: Any) -> Any:
        if isinstance(data, dict) and "version_policy" not in data:
            raise ValueError(
                "memory manifest must declare version_policy explicitly; "
                "default software selection should stay machine-readable"
            )
        return data


class MemoryPluginManifest(AdapterManifest):
    kind: Literal["memory_plugin"] = "memory_plugin"
    id: str
    version: str
    agent: str
    memory: str
    entry: EntryPoints
    runtime: dict[str, Any] = Field(default_factory=dict)
    capabilities: dict[str, Any] = Field(default_factory=dict)
    phases: dict[str, Any] = Field(default_factory=dict)
    integration: dict[str, Any] = Field(default_factory=dict)
    lifecycle: dict[str, Any] = Field(default_factory=dict)


class TraceManifest(BaseModel):
    kind: Literal["trace"] = "trace"
    id: str
    version: str
    protocols: list[
        Literal[
            "openai-chat-completions",
            "openai-responses",
            "openai-embeddings",
            "memory-http",
            "openclaw-session",
        ]
    ] = Field(min_length=1)
    entry: EntryPoints = Field(default_factory=EntryPoints)
    runtime: dict[str, Any] = Field(default_factory=dict)
    capabilities: dict[str, Any] = Field(default_factory=dict)


class SmokeManifest(BaseModel):
    kind: Literal["smoke"] = "smoke"
    id: str
    version: str
    scope: dict[str, Any] = Field(default_factory=dict)
    entry: SmokeEntryPoints
    stages: list[str] = Field(default_factory=list)
    required_evidence: list[str] = Field(default_factory=list)
    pass_criteria: dict[str, Any] = Field(default_factory=dict)
    notes: str | None = None
