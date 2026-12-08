"""Offline comparison kernel. No deployment calls, report writes or promotion."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields
from fractions import Fraction
import json
from hashlib import sha256
import math
from pathlib import Path
import re

from .. import __version__
from ..deployment_compose import TOKEN_PROXY_SERVICE
from .schema import sha256_json, validate_definition, validate_document
from .snapshot import build_snapshot, recompute_primary, workload_key
from .stats import QUALITY_METHOD, LATENCY_METHOD, bootstrap_quality, bootstrap_delta


_UNSET = object()


@dataclass(frozen=True, init=False)
class CompareOptions:
    quality_margin: float = 0.01
    alpha: float = 0.05
    min_coverage: float = 0.95
    min_effect: float = 0.05
    guardrail_margin: float = 0.05
    min_request_success: float = 0.99
    max_success_drop: float = 0.01
    max_system_failure_rate: float = 0.0
    min_runs: int = 3
    bootstrap_iterations: int = 2000
    required_metrics: tuple[str, ...] = ()
    primary_metrics: tuple[str, ...] = ()
    allow_unrevisioned_models: bool = False
    method_version: str = "compare/v1"

    _explicit_fields: frozenset[str] = field(
        default=frozenset(), init=False, repr=False, compare=False
    )

    def __init__(
        self,
        quality_margin=_UNSET,
        alpha=_UNSET,
        min_coverage=_UNSET,
        min_effect=_UNSET,
        guardrail_margin=_UNSET,
        min_request_success=_UNSET,
        max_success_drop=_UNSET,
        max_system_failure_rate=_UNSET,
        min_runs=_UNSET,
        bootstrap_iterations=_UNSET,
        required_metrics=(),
        primary_metrics=(),
        method_version="compare/v1",
        allow_unrevisioned_models=_UNSET,
    ):
        # Keep effective defaults numeric while remembering explicit default-valued overrides.
        supplied = locals()
        for definition in fields(self):
            if definition.init:
                value = supplied[definition.name]
                object.__setattr__(
                    self,
                    definition.name,
                    definition.default if value is _UNSET else value,
                )
        object.__setattr__(
            self,
            "_explicit_fields",
            frozenset(
                name
                for name, value in supplied.items()
                if name != "self"
                and value is not _UNSET
                and (name not in ("required_metrics", "primary_metrics") or value)
            ),
        )
        self.__post_init__()

    def __post_init__(self):
        for name in ("required_metrics", "primary_metrics"):
            value = getattr(self, name)
            if not isinstance(value, tuple) or any(
                not isinstance(v, str) for v in value
            ):
                raise ValueError("invalid_metric_policy")
            if len(set(value)) != len(value):
                raise ValueError("invalid_metric_policy")
        if not self.required_metrics and self.primary_metrics:
            object.__setattr__(self, "required_metrics", self.primary_metrics)
        if bool(self.required_metrics) != bool(self.primary_metrics) or not set(
            self.primary_metrics
        ) <= set(self.required_metrics):
            raise ValueError("invalid_metric_policy")
        if type(self.allow_unrevisioned_models) is not bool:
            raise ValueError("invalid_revision_policy")
        if self.max_system_failure_rate != 0 or type(
            self.max_system_failure_rate
        ) not in (int, float):
            raise ValueError("invalid_failure_policy")
        if not isinstance(self.method_version, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", self.method_version
        ):
            raise ValueError("invalid_method_version")
        validate_definition(
            self.method_version, "deployment-context.schema.json", "label"
        )
        payload = self.policy() or {
            **self._fields(),
            "required_metrics": ["recall.p95_ms"],
            "primary_metrics": ["recall.p95_ms"],
        }
        validate_definition(payload, "compare-result.schema.json", "policy")

    def _fields(self):
        return {
            k: v
            for k, v in asdict(self).items()
            if (k != "allow_unrevisioned_models" or v) and k not in (
                "method_version",
                "required_metrics",
                "primary_metrics",
                "_explicit_fields",
            )
        }

    def policy(self) -> dict | None:
        if not self.required_metrics:
            return None
        return {
            **self._fields(),
            "required_metrics": list(self.required_metrics),
            "primary_metrics": list(self.primary_metrics),
        }


@dataclass(frozen=True)
class SnapshotInput:
    snapshot: dict
    source_ref: str
    snapshot_sha256: str


@dataclass(frozen=True)
class ResolvedGroup:
    inputs: tuple[SnapshotInput, ...]
    attempts: tuple[dict, ...]
    planned_count: int | None
    comparison_policy: dict | None


def _attempt(snapshot, combination, round_number=1):
    execution = snapshot["execution"]
    kind = execution["failure_kind"]
    valid = snapshot["validity"]["valid"]
    return dict(
        run_id=snapshot["run_id"],
        round=round_number,
        combination=combination,
        status=(
            "completed"
            if valid is True and kind is None
            else "failed" if valid is False or kind else "running"
        ),
        failure_kind=kind,
        reason=None,
        started_at=execution["started_at"],
        ended_at=execution["ended_at"],
        preparation=dict(
            state_verified=execution["state_verified"],
            state_digest=(
                snapshot["protocol"]["state"]["expected_digest"]
                if snapshot["protocol"] and execution["state_verified"]
                else None
            ),
        ),
    )


def _read(path, root):
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("archive_path_escape")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("invalid_comparison_input") from None


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}", value
    ):
        raise ValueError("invalid_input_identifier")
    return value


def resolve_inputs(paths: Sequence[Path], *, cwd: Path) -> dict[str, ResolvedGroup]:
    """Expand runs, suites and experiments, retaining unsuccessful planned attempts.

    Source locators are private in-memory references. Task7 replaces them with
    self-contained archive paths. A missing snapshot is built without writing.
    """
    cwd = Path(cwd).resolve()
    groups, snapshots, run_groups, visited = {}, {}, {}, set()
    explicit_groups, origins = set(), {}

    def group(name):
        _identifier(name)
        return groups.setdefault(name, dict(inputs={}, attempts={}, policy=None))

    def bind(run_id, name, explicit):
        old_name = run_groups.get(run_id)
        if old_name is not None and old_name != name:
            if not explicit:
                return old_name
            if run_id in explicit_groups:
                raise ValueError("conflicting_run_combination")
            old, new = group(old_name), group(name)
            for key in ("inputs", "attempts"):
                if run_id in old[key]:
                    new[key][run_id] = old[key].pop(run_id)
            if run_id in new["attempts"]:
                new["attempts"][run_id]["combination"] = name
        run_groups[run_id] = name
        if explicit:
            explicit_groups.add(run_id)
        return name

    def policy_for(g, policy):
        if policy is None:
            return
        validate_definition(policy, "compare-result.schema.json", "policy")
        if g["policy"] is not None and g["policy"] != policy:
            raise ValueError("conflicting_input_policy")
        g["policy"] = deepcopy(policy)

    def add_input(run, name=None, expected_id=None):
        path = run / "reports/metric_snapshot.json"
        snapshot = _read(path, run) if path.exists() else build_snapshot(run)
        validate_document(snapshot, "metric-snapshot.schema.json")
        # A cache beside a live archive must describe its current final evidence.
        # A standalone snapshot copy remains an immutable comparison input.
        if path.exists() and (run / "run.json").exists():
            files = snapshot["created_from"]["files"]
            if not files.get("run.json"):
                raise ValueError("stale_snapshot_provenance")
            for relative, expected in files.items():
                source = run / relative
                if not source.resolve().is_relative_to(run.resolve()):
                    raise ValueError("archive_path_escape")
                try:
                    observed = (
                        sha256(source.read_bytes()).hexdigest()
                        if source.exists()
                        else None
                    )
                except OSError:
                    raise ValueError("stale_snapshot_provenance") from None
                if observed != expected:
                    raise ValueError("stale_snapshot_provenance")
        run_id, digest = snapshot["run_id"], sha256_json(snapshot)
        if expected_id is not None and expected_id != run_id:
            raise ValueError("manifest_run_identity_mismatch")
        if run_id in snapshots and snapshots[run_id] != digest:
            raise ValueError("conflicting_run_identity")
        context_path = run / "records/deployment_context.json"
        context = _read(context_path, run) if context_path.is_file() else None
        if context:
            validate_document(context, "deployment-context.schema.json")
            if name is not None and name != context["combination"]:
                raise ValueError("conflicting_run_combination")
        explicit = name is not None or context is not None
        name = bind(
            run_id, name or (context["combination"] if context else "default"), explicit
        )
        snapshots[run_id] = digest
        g = group(name)
        g["inputs"][run_id] = SnapshotInput(
            deepcopy(snapshot), str(path.absolute()), digest
        )
        if run_id not in g["attempts"]:
            g["attempts"][run_id] = _attempt(
                snapshot, name, context["preparation_result"]["round"] if context else 1
            )
            if context:
                g["attempts"][run_id]["preparation"] = {
                    k: context["preparation_result"][k]
                    for k in ("state_verified", "state_digest")
                }
            origins[run_id] = "inferred"
        policy_path = run / "records/declared_policy.json"
        if policy_path.is_file():
            policy = _read(policy_path, run)
            if sha256_json(policy) != snapshot["execution"]["declared_policy_sha256"]:
                raise ValueError("declared_policy_hash_mismatch")
            policy_for(g, policy)
        return name

    def add_attempt(row, *, explicit):
        if explicit:
            validate_definition(row, "deployment-context.schema.json", "attempt")
            attempt = deepcopy(row)
        else:
            name, run_id = _identifier(row["combination"]), _identifier(row["run_id"])
            evidence = row.get("experiment_evidence") or {}
            kind = evidence.get("failure_kind")
            if kind not in (
                None,
                "harness_failure",
                "system_failure",
                "unknown_failure",
            ):
                kind = "unknown_failure"
            status = {
                "passed": "completed",
                "failed": "failed",
                "pending": "not_started",
                "interrupted": "cancelled",
            }.get(row.get("status"), "running")
            attempt = dict(
                run_id=run_id,
                round=1,
                combination=name,
                status=status,
                failure_kind=kind,
                reason="legacy_attempt_evidence",
                started_at=None,
                ended_at=None,
                preparation=dict(state_verified=None, state_digest=None),
            )
        name, run_id = attempt["combination"], attempt["run_id"]
        bind(run_id, name, True)
        g = group(name)
        old, origin = g["attempts"].get(run_id), origins.get(run_id)
        if old is not None and origin != "inferred":

            def status(a):
                return "completed" if a["status"] == "passed" else a["status"]

            if status(old) != status(attempt) or (
                old["failure_kind"] != attempt["failure_kind"]
                and (
                    old["failure_kind"] is not None
                    and attempt["failure_kind"] is not None
                    or status(old) == "completed"
                )
            ):
                raise ValueError("conflicting_attempt_identity")
            if explicit and origin == "manifest" and old != attempt:
                raise ValueError("conflicting_attempt_identity")
            if not explicit and origin == "manifest":
                if (
                    attempt["failure_kind"] is not None
                    and attempt["failure_kind"] != old["failure_kind"]
                ):
                    raise ValueError("conflicting_attempt_identity")
                return name
            if (
                explicit
                and old["failure_kind"] is not None
                and old["failure_kind"] != attempt["failure_kind"]
            ):
                raise ValueError("conflicting_attempt_identity")
            if not explicit:
                attempt["failure_kind"] = attempt["failure_kind"] or old["failure_kind"]
        g["attempts"][run_id] = attempt
        origins[run_id] = "manifest" if explicit else "legacy"
        return name

    def run_root(path):
        return next(
            (p for p in (path, *path.parents) if p.name == "runs"), cwd / "runs"
        )

    def manifest_path(value, parent):
        if not isinstance(value, str) or "\\" in value or ".." in Path(value).parts:
            raise ValueError("invalid_manifest_path")
        path = Path(value)
        if not path.is_absolute():
            path = (parent / path) if (parent / path).exists() else cwd / path
        if not (
            path.resolve().is_relative_to(cwd)
            or path.resolve().is_relative_to(parent.resolve())
            or path.resolve().is_relative_to(run_root(parent))
        ):
            raise ValueError("archive_path_escape")
        return path

    def archived_policies(data, names):
        common = data.get("comparison_policy")
        if "policy_sha256" in data and data["policy_sha256"] != (sha256_json(common) if common else None):
            raise ValueError("declared_policy_hash_mismatch")
        per_group = data.get("comparison_policies")
        if per_group is not None and (not isinstance(per_group, dict) or per_group.keys() != names):
            raise ValueError("invalid_experiment_policies")
        hashes = data.get("policy_sha256_by_combination")
        if hashes is not None and (not isinstance(hashes, dict) or hashes.keys() != names):
            raise ValueError("declared_policy_hash_mismatch")
        for name in names:
            policy = per_group[name] if per_group is not None else common
            if common is not None and policy != common:
                raise ValueError("conflicting_input_policy")
            policy_for(group(name), policy)
            if hashes is not None and hashes[name] != (sha256_json(policy) if policy else None):
                raise ValueError("declared_policy_hash_mismatch")

    def visit(path, authoritative=None):
        path = Path(path)
        if not path.is_absolute():
            path = cwd / path
        path = path.resolve()
        token = (path, authoritative)
        if token in visited:
            return
        visited.add(token)
        if path.is_file():
            if path.name not in (
                "experiment.json",
                "suite_summary.json",
                "metric_snapshot.json",
            ):
                raise ValueError("unsupported_comparison_input")
            path = (
                path.parent.parent
                if path.name == "metric_snapshot.json"
                else path.parent
            )
        experiment, suite = path / "experiment.json", path / "suite_summary.json"
        if experiment.is_file():
            data = _read(experiment, path)
            if data.get("schema") not in (
                "profiling-experiment/1",
                "profiling-experiment/2",
            ):
                raise ValueError("unsupported_experiment_schema")
            explicit = data["schema"] == "profiling-experiment/2"
            names = set()
            if explicit:
                attempts, repeat = data.get("attempts"), data.get("repeat")
                if (
                    not isinstance(attempts, list)
                    or not attempts
                    or type(repeat) is not int
                    or repeat < 1
                ):
                    raise ValueError("missing_attempt_manifest")
                ids, slots = set(), set()
                for row in attempts:
                    validate_definition(
                        row, "deployment-context.schema.json", "attempt"
                    )
                    slot = (row["combination"], row["round"])
                    if row["run_id"] in ids or slot in slots:
                        raise ValueError("duplicate_attempt_slot")
                    ids.add(row["run_id"])
                    slots.add(slot)
                    names.add(row["combination"])
                if slots != {(name, r) for name in names for r in range(1, repeat + 1)}:
                    raise ValueError("incomplete_attempt_grid")
                for row in attempts:
                    add_attempt(row, explicit=True)
                    child = run_root(path) / row["run_id"]
                    if child.is_dir() and (
                        (child / "run.json").is_file()
                        or (child / "reports/metric_snapshot.json").is_file()
                    ):
                        add_input(child, row["combination"], row["run_id"])
            for value in data.get("suite_dirs", []) or (
                [data["suite_dir"]] if data.get("suite_dir") else []
            ):
                visit(
                    manifest_path(value, path),
                    authoritative=frozenset(ids) if explicit else None,
                )
            archived_policies(data, names)
            return
        if suite.is_file():
            data = _read(suite, path)
            explicit = data.get("schema") == "deployment-suite/2"
            manifest = {}
            if explicit:
                rows = data.get("attempts")
                if not isinstance(rows, list) or not rows:
                    raise ValueError("missing_attempt_manifest")
                slots = set()
                for row in rows:
                    add_attempt(row, explicit=True)
                    slot = (row["combination"], row["round"])
                    if row["run_id"] in manifest or slot in slots:
                        raise ValueError("duplicate_attempt_slot")
                    manifest[row["run_id"]] = row
                    slots.add(slot)
                archived_policies(data, {row["combination"] for row in rows})
                if len(data.get("combinations", [])) != len(manifest) or {
                    row["run_id"] for row in data["combinations"]} != manifest.keys():
                    raise ValueError("incomplete_suite_manifest")
            for row in data.get("combinations", []):
                name, run_id = _identifier(row["combination"]), _identifier(
                    row["run_id"]
                )
                if authoritative is not None and run_id not in authoritative:
                    raise ValueError("unplanned_suite_run")
                if explicit:
                    attempt = manifest[run_id]
                    expected = {"planned": "pending", "not_started": "pending", "running": "running",
                                "completed": "passed", "passed": "passed", "failed": "failed", "cancelled": "interrupted"}
                    if row["combination"] != attempt["combination"] or row["status"] != expected[attempt["status"]]:
                        raise ValueError("conflicting_attempt_identity")
                    if "failure_kind" in row and row["failure_kind"] != attempt["failure_kind"]:
                        raise ValueError("conflicting_attempt_identity")
                else:
                    add_attempt(row, explicit=False)
                child = run_root(path) / run_id
                if child.is_dir() and (
                    (child / "run.json").is_file()
                    or (child / "reports/metric_snapshot.json").is_file()
                ):
                    add_input(child, name, run_id)
            return
        if not path.is_dir():
            raise ValueError("comparison_input_unavailable")
        add_input(path)

    for path in paths:
        visit(path)
    return {
        name: ResolvedGroup(
            tuple(g["inputs"][k] for k in sorted(g["inputs"])),
            tuple(g["attempts"][k] for k in sorted(g["attempts"])),
            (
                len(g["attempts"])
                if all(origins[k] != "legacy" for k in g["attempts"])
                else None
            ),
            g["policy"],
        )
        for name, g in sorted(groups.items())
        if g["inputs"] or g["attempts"]
    }


def _inputs(group):
    rows = {}
    for item in group.inputs:
        validate_document(item.snapshot, "metric-snapshot.schema.json")
        if item.snapshot_sha256 != sha256_json(item.snapshot):
            raise ValueError("snapshot_hash_mismatch")
        run_id = item.snapshot["run_id"]
        if run_id in rows and rows[run_id] != item.snapshot:
            raise ValueError("conflicting_run_identity")
        rows[run_id] = deepcopy(item.snapshot)
    return rows


def _account(group, side, name):
    snapshots = _inputs(group)
    if group.planned_count is not None and (
        type(group.planned_count) is not int or group.planned_count < 0
    ):
        raise ValueError("invalid_planned_count")
    attempts = {}
    for row in group.attempts:
        validate_definition(row, "deployment-context.schema.json", "attempt")
        if row["combination"] != name:
            raise ValueError("attempt_combination_mismatch")
        if row["run_id"] in attempts and attempts[row["run_id"]] != row:
            raise ValueError("conflicting_attempt_identity")
        attempts[row["run_id"]] = deepcopy(row)
    missing_attempts = set(snapshots) - attempts.keys()
    for run_id in missing_attempts:
        attempts[run_id] = _attempt(snapshots[run_id], name)
    summary = dict(
        planned=group.planned_count,
        attempted=0,
        completed=0,
        system_failures=0,
        harness_failures=0,
        unknown_failures=0,
    )
    available, excluded, reasons = [], [], []
    preparation_verified = True
    if missing_attempts:
        reasons.append("missing_attempt_evidence")
    for run_id, row in sorted(attempts.items()):
        snapshot = snapshots.get(run_id)
        attempted = (
            row["status"] not in ("planned", "not_started")
            or row["started_at"] is not None
            or row["failure_kind"] is not None
            or snapshot is not None
            and (
                snapshot["execution"]["failure_kind"] is not None
                or snapshot["execution"]["started_at"] is not None
            )
        )
        summary["attempted"] += int(attempted)
        kind = row["failure_kind"]
        observed = snapshot["execution"]["failure_kind"] if snapshot else None
        if observed is not None and kind not in (None, observed):
            reasons.append("attempt_failure_mismatch")
            kind = (
                "system_failure"
                if "system_failure" in (kind, observed)
                else "unknown_failure"
            )
        else:
            kind = kind or observed
        completed = (
            row["status"] in ("passed", "completed")
            and kind is None
            and snapshot is not None
            and snapshot["validity"]["valid"] is True
        )
        if completed:
            protocol = snapshot["protocol"]
            prep = row["preparation"]
            preparation_verified &= bool(
                protocol
                and prep["state_digest"] is not None
                and prep["state_digest"] == protocol["state"]["expected_digest"]
                and (
                    protocol["state"]["policy"] == "read_only_seeded"
                    or prep["state_verified"] is True
                )
            )
            available.append(snapshot)
            summary["completed"] += 1
        else:
            if attempted:
                kind = kind or "unknown_failure"
                summary[kind.replace("_failure", "_failures")] += 1
            excluded.append(
                dict(
                    run_id=run_id,
                    side=side,
                    reason=(
                        "run_unavailable"
                        if snapshot is None
                        else snapshot["validity"]["excluded_reason"] or "run_excluded"
                    ),
                    failure_kind=kind,
                )
            )
        row["failure_kind"] = kind
        if row["status"] not in ("passed", "completed", "failed"):
            reasons.append("unfinished_attempts")
    if group.planned_count is None or group.planned_count != len(attempts):
        reasons.append("incomplete_attempt_plan")
    return dict(
        preparation_verified=preparation_verified,
        runs=available,
        snapshots=list(snapshots.values()),
        attempts=list(attempts.values()),
        counts=summary,
        excluded=excluded,
        reasons=reasons,
    )


def _controlled(snapshot, policy=None):
    p = snapshot["protocol"]
    if (
        not p
        or p["controls_status"] != "verified"
        or p["state"]["policy"] == "carry_over"
        or not p["state"]["expected_digest"]
        or not p["state"]["preparation_sha256"]
        or not p["entrypoint"]
        or not p["benchmark_implementation_sha256"]
        or any(v is None for v in p["measurement"].values())
        or snapshot["performance"]["source"] == "unavailable"
    ):
        return False
    if p["quality"]["capability"] == "scored" and any(
        p["quality"][k] is None for k in ("prompt_sha256", "settings_sha256")
    ):
        return False
    if snapshot["execution"]["state_verified"] is not True:
        return False
    models = list(p["models"].values())
    if p["quality"]["capability"] != "performance_only":
        models.append(p["quality"]["judge"])
    if any(m and "source" in m for m in models):
        from ..model_identity import controls_status
        from .snapshot import control_gaps

        if control_gaps(snapshot):
            return False

        allow = bool(policy and policy.get("allow_unrevisioned_models")
                     and sha256_json(policy) == snapshot["execution"]["declared_policy_sha256"])
        if controls_status(p["models"], p["quality"]["judge"], allow_unrevisioned=allow) != "verified":
            return False
    if not models or any(
        not m
        or m["status"] != "verified"
        or not m["provider_class"]
        or not m["model_id"]
        or not m["settings_sha256"]
        for m in models
    ):
        return False
    if not p["resource_limits"] or any(
        v["cpus"] is None or v["memory_mb"] is None
        for v in p["resource_limits"].values()
    ):
        return False
    work = snapshot["fingerprint"]["workload"]
    if any(
        work[k] is None
        for k in (
            "benchmark_id",
            "benchmark_version",
            "dataset_sha256",
            "model_mode",
            "memory_integration",
            "topology",
        )
    ):
        return False
    return all(v is not None for v in snapshot["hardware"]["facts"].values()) and all(
        v is not None for v in work["execution"].values()
    )


def _differences(a, b, path=""):
    if isinstance(a, dict) and isinstance(b, dict):
        result = []
        for key in sorted(a.keys() | b.keys()):
            token = key.replace("~", "~0").replace("/", "~1")
            result.extend(_differences(a.get(key), b.get(key), path + "/" + token))
        return result
    return [] if a == b else [(path, a, b)]


def _comparability(a, b):
    reasons, diffs = [], []
    rows = a + b
    if not rows:
        return reasons, diffs
    first = rows[0]
    if (
        len(
            {
                s["performance"]["source"]
                for s in rows
                if s["performance"]["source"] != "unavailable"
            }
        )
        > 1
    ):
        reasons.append("performance_source_mismatch")
    for key in first["hardware"]["facts"]:
        if (
            len(
                {
                    s["hardware"]["facts"][key]
                    for s in rows
                    if s["hardware"]["facts"][key] is not None
                }
            )
            > 1
        ):
            reasons.append("hardware_facts_mismatch")
    for s in rows:
        if s["hardware"]["profile"] != s["fingerprint"]["workload"]["hardware_profile"]:
            reasons.append("hardware_profile_mismatch")
        if s["protocol"] is not None and s["fingerprint"]["workload"][
            "protocol_sha256"
        ] != sha256_json(s["protocol"]):
            reasons.append("protocol_hash_mismatch")
        if (
            s["fingerprint"]["workload"] != first["fingerprint"]["workload"]
            or s["protocol"] != first["protocol"]
        ):
            reasons.append("fixed_conditions_mismatch")
        if (
            s["created_from"]["extractor_version"]
            != first["created_from"]["extractor_version"]
        ):
            reasons.append("extractor_version_mismatch")
    for side in (a, b):
        if side and any(
            s["fingerprint"]["variant"] != side[0]["fingerprint"]["variant"]
            for s in side
        ):
            reasons.append("mixed_variant")
    if a and b:
        target = first["protocol"]["optimization_target"] if first["protocol"] else []
        topology = first["fingerprint"]["workload"]["topology"] or {}
        aliases = {
            value
            for key, value in topology.items()
            if key in target
            and isinstance(value, str)
            and sum(value == other for other in topology.values()) == 1
        }
        for path, old, new in _differences(
            a[0]["fingerprint"]["variant"], b[0]["fingerprint"]["variant"]
        ):
            parts = path.split("/")[1:]
            allowed = parts == ["deployment_config_sha256"] or (
                len(parts) >= 2
                and parts[1].split("~1")[0] != TOKEN_PROXY_SERVICE
                and any(
                    parts[1].split("~1")[0] == t
                    or parts[1].split("~1")[0].startswith(t + "_")
                    for t in target
                )
            )
            if len(parts) == 2 and parts[0] == "versions" and parts[1] in aliases:
                allowed = True
            if not allowed:
                reasons.append("fixed_variant_mismatch")

            # Unknown values are represented by hashes rather than archive free text.
            def label(value):
                return None if value is None else "sha256:" + sha256_json(value)

            diffs.append(dict(field=path, baseline=label(old), candidate=label(new)))
    return sorted(set(reasons)), diffs


def _mean(values):
    return (
        float(sum(Fraction(str(v)) for v in values) / len(values)) if values else None
    )


def _seed(a, b, metric, options):
    return int(
        sha256_json(
            dict(
                baseline=sorted(s["run_id"] for s in a),
                candidate=sorted(s["run_id"] for s in b),
                metric=metric,
                method=options.method_version,
                policy=options.policy(),
            )
        )[:16],
        16,
    )


def _quality(a, b, opt, controlled, seed):
    qa, qb = [s["quality"] for s in a], [s["quality"] for s in b]
    ma, mb = _mean(
        [q["primary_score"] for q in qa if q["primary_score"] is not None]
    ), _mean([q["primary_score"] for q in qb if q["primary_score"] is not None])
    result = dict(
        state="inconclusive",
        baseline_mean=ma,
        candidate_mean=mb,
        delta_quality=(
            float(Fraction(str(mb)) - Fraction(str(ma)))
            if ma is not None and mb is not None
            else None
        ),
        lower_bound=None,
        upper_bound=None,
        margin=opt.quality_margin,
        method=QUALITY_METHOD,
        degenerate=None,
        paired_count=None,
    )
    if not qa or not qb:
        return result
    if all(q["capability"] == "performance_only" for q in qa + qb):
        complete = controlled
        for s in a + b:
            p = s["protocol"]
            declarations = (
                p["quality"]["correctness_checks"]
                if p and p["quality"]["capability"] == "performance_only"
                else []
            )
            checks = s["quality"]["correctness_checks"]
            complete &= (
                bool(declarations)
                and len(checks) == len({c["id"] for c in checks})
                and len(declarations) == len({c["id"] for c in declarations})
                and len(checks) == len(declarations)
                and {c["id"] for c in checks} == {c["id"] for c in declarations}
            )
            for c in checks:
                declaration = next(
                    (d for d in declarations if d["id"] == c["id"]), None
                )
                if not declaration or c["state"] != "passed" or c["observed"] is None:
                    complete = False
                    continue
                value, threshold = c["observed"], declaration["threshold"]
                if isinstance(value, bool) != isinstance(threshold, bool):
                    complete = False
                elif not {
                    "eq": value == threshold,
                    "gte": value >= threshold,
                    "lte": value <= threshold,
                }[declaration["operator"]]:
                    complete = False
        if complete:
            result.update(state="not_applicable", method=None)
        return result
    first = qa[0]
    same = ("primary_metric", "score_kind", "aggregation", "expected_case_set_sha256")
    complete = controlled and len(a) >= opt.min_runs and len(b) >= opt.min_runs
    for s in a + b:
        q = s["quality"]
        complete &= (
            q["capability"] == "scored"
            and q["evaluation_coverage"] == 1
            and bool(q["cases"])
            and len(q["cases"]) == q["case_total"] == q["case_graded"]
            and all(q[k] == first[k] for k in same)
            and q["cases"].keys() == first["cases"].keys()
            and q["groups"] == first["groups"]
            and q["expected_case_set_sha256"] is not None
            and s["protocol"] is not None
            and s["protocol"]["quality"]["capability"] == "scored"
            and q["primary_metric"] == s["protocol"]["quality"]["primary_metric"]
            and q["aggregation"] == s["protocol"]["quality"]["aggregation"]
            and q["expected_case_set_sha256"]
            == s["protocol"]["expected_case_set_sha256"]
            and q["primary_score"] is not None
            and recompute_primary(q) == q["primary_score"]
        )
    result["paired_count"] = len(set.intersection(*(set(q["cases"]) for q in qa + qb)))
    if complete:
        value = bootstrap_quality(
            [q["primary_score"] for q in qa],
            [q["primary_score"] for q in qb],
            margin=opt.quality_margin,
            alpha=opt.alpha,
            min_runs=opt.min_runs,
            seed=seed,
            iterations=opt.bootstrap_iterations,
        )
        result.update(
            state=value["gate"], **{k: v for k, v in value.items() if k != "gate"}
        )
    return result


def _rate(runs, metric, field):
    rows = [s["performance"]["metrics"].get(metric) for s in runs]
    if not rows or any(m is None or m[field] is None or not m["count"] for m in rows):
        return None
    count = sum(m["count"] for m in rows)
    if field == "success_rate":
        return float(sum(Fraction(str(m[field])) * m["count"] for m in rows) / count)
    if any(m[field] == 0 for m in rows):
        return None
    return float(
        Fraction(count)
        / sum(Fraction(m["count"]) / Fraction(str(m[field])) for m in rows)
    )


def _less(value, threshold):
    # Relative deltas subtract 1; allow only division/subtraction roundoff at 1.
    return value < threshold and not math.isclose(
        value,
        threshold,
        rel_tol=0,
        abs_tol=4 * math.ulp(max(abs(1 + value), abs(1 + threshold))),
    )


def _complete_latency(metric):
    if not metric or not metric["count"] or not metric["samples_ms"]:
        return False
    retained = len(metric["samples_ms"])
    full = metric.get("duration_count")
    if full is None:
        return not metric["samples_truncated"] and retained == metric["count"]
    return (
        full == metric["count"]
        and retained == min(full, 10000)
        and metric["samples_truncated"] == (full > 10000)
    )


def _metric(a, b, name, opt, controlled, seed):
    samples = [
        [s["performance"]["metrics"].get(name, {}).get("samples_ms", []) for s in side]
        for side in (a, b)
    ]
    estimates = {
        f"p{q}_ms": bootstrap_delta(
            *samples, q=q / 100, seed=seed, iterations=opt.bootstrap_iterations
        )
        for q in (50, 95)
    }
    rates, qps = [
        [_rate(side, name, field) for side in (a, b)]
        for field in ("success_rate", "qps")
    ]

    def points(values):
        old, new = values
        return dict(
            baseline=old,
            candidate=new,
            delta=(
                float(Fraction(str(new)) - Fraction(str(old)))
                if old is not None and new is not None
                else None
            ),
        )

    timing_complete = bool(a and b) and all(
        _complete_latency(s["performance"]["metrics"].get(name)) for s in a + b
    )
    if not timing_complete:
        for estimate in estimates.values():
            estimate["ci95"] = None
    complete = timing_complete and None not in rates
    ci = estimates["p95_ms"]["ci95"]
    verdict = guard = "inconclusive"
    if complete and controlled and ci:
        if _less(opt.guardrail_margin, ci[0]):
            verdict = guard = "regressed"
        else:
            if _less(ci[1], opt.guardrail_margin):
                guard = "passed"
            if _less(ci[1], -opt.min_effect):
                verdict = "improved"
    return {
        **estimates,
        "success_rate": points(rates),
        "qps": points(qps),
        "verdict": verdict,
        "guardrail": guard,
    }


def _options(group_a, group_b, options):
    policy = group_a.comparison_policy or group_b.comparison_policy
    if policy is None:
        return options
    validate_definition(policy, "compare-result.schema.json", "policy")
    values = deepcopy(policy)
    overrides = {
        **options._fields(),
        "allow_unrevisioned_models": options.allow_unrevisioned_models,
        "required_metrics": options.required_metrics,
        "primary_metrics": options.primary_metrics,
    }
    values.update({k: v for k, v in overrides.items() if k in options._explicit_fields})
    values.update(
        required_metrics=tuple(values["required_metrics"]),
        primary_metrics=tuple(values["primary_metrics"]),
        method_version=options.method_version,
    )
    return CompareOptions(**values)


def _compare(a_group, b_group, name, opt):
    a, b = _account(a_group, "baseline", name), _account(b_group, "candidate", name)
    policy = opt.policy()
    policy_hash = sha256_json(policy) if policy else None
    reasons = list(a["reasons"] + b["reasons"])
    drift, diffs = _comparability(a["runs"], b["runs"])
    reasons.extend(drift)
    overlap = {s["run_id"] for s in a["snapshots"]} & {
        s["run_id"] for s in b["snapshots"]
    }
    if overlap:
        reasons.append("overlapping_run_ids")
    controlled = (
        bool(a["runs"] and b["runs"])
        and not drift
        and not overlap
        and a["preparation_verified"]
        and b["preparation_verified"]
        and all(_controlled(s, policy) for s in a["runs"] + b["runs"])
    )
    predeclared = (
        bool(policy)
        and bool(a["runs"] and b["runs"])
        and all(
            s["execution"]["declared_policy_sha256"] == policy_hash
            for s in a["runs"] + b["runs"]
        )
    )
    for g in (a_group, b_group):
        if g.comparison_policy is not None and g.comparison_policy != policy:
            predeclared = False
    for snapshot in a["runs"] + b["runs"]:
        protocol = snapshot.get("protocol")
        if protocol and any(m and m.get("revision_status") == "model_revision_unverifiable"
                            for m in [*protocol["models"].values(), protocol["quality"]["judge"]]):
            reasons.append("model_revision_unverifiable")
            break
    if not predeclared:
        reasons.append("policy_not_predeclared")
    if not controlled:
        reasons.append("unverified_controls")
    if not policy:
        reasons.append("missing_metric_policy")
    quality_seed = _seed(a["runs"], b["runs"], "quality:" + QUALITY_METHOD, opt)
    quality = _quality(a["runs"], b["runs"], opt, controlled, quality_seed)
    if quality["state"] == "inconclusive":
        reasons.append("quality_inconclusive")
    reliability = "passed"
    rel_reasons = []
    for side in (a, b):
        counts = side["counts"]
        if counts["attempted"] and Fraction(
            counts["system_failures"], counts["attempted"]
        ) > Fraction(str(opt.max_system_failure_rate)):
            reliability = "regressed"
            rel_reasons.append("system_failure_rate")
        elif reliability != "regressed" and (
            side["reasons"]
            or counts["unknown_failures"]
            or not controlled
            or len(side["runs"]) < opt.min_runs
        ):
            reliability = "inconclusive"
            rel_reasons.append("incomplete_reliability_evidence")
    names = sorted(
        set().union(*(s["performance"]["metrics"] for s in a["runs"] + b["runs"]))
    )
    required = {m.removesuffix(".p95_ms") for m in opt.required_metrics}
    primary = {m.removesuffix(".p95_ms") for m in opt.primary_metrics}
    metric_names = sorted(set(names) | required)
    seeds = {
        m: _seed(a["runs"], b["runs"], m + ":" + LATENCY_METHOD, opt)
        for m in metric_names
    }
    metrics = {
        m: _metric(a["runs"], b["runs"], m, opt, controlled, seeds[m])
        for m in metric_names
    }
    missing = []
    for name_metric in sorted(required):
        if (
            any(
                not _complete_latency(m := s["performance"]["metrics"].get(name_metric))
                or m["success_rate"] is None
                for s in a["runs"] + b["runs"]
            )
            or not a["runs"]
            or not b["runs"]
        ):
            missing.append(name_metric + ".p95_ms")
        rate = metrics[name_metric]["success_rate"]
        old, new = rate["baseline"], rate["candidate"]
        if new is not None and (
            Fraction(str(new)) < Fraction(str(opt.min_request_success))
            or (
                old is not None
                and Fraction(str(old)) - Fraction(str(new))
                > Fraction(str(opt.max_success_drop))
            )
        ):
            reliability = "regressed"
            rel_reasons.append("request_success_regression")
        elif reliability != "regressed" and (
            old is None
            or new is None
            or Fraction(str(old)) < Fraction(str(opt.min_request_success))
        ):
            reliability = "inconclusive"
            rel_reasons.append("request_success_unavailable")
    guards = [metrics[m]["guardrail"] for m in required]
    required_state = (
        "inconclusive"
        if missing or not policy
        else (
            "regressed"
            if "regressed" in guards
            else "passed" if all(g == "passed" for g in guards) else "inconclusive"
        )
    )
    if missing:
        reasons.append("missing_required_metrics")
    improved = any(metrics[m]["verdict"] == "improved" for m in primary)
    if policy and not improved:
        reasons.append("no_primary_improvement")
    regressed = any(metrics[m]["verdict"] == "regressed" for m in required)
    if quality["state"] == "regressed":
        verdict = "quality_regression"
    elif not a["runs"] or not b["runs"]:
        verdict = "invalid"
    elif drift:
        verdict = "incomparable"
    elif reliability == "regressed":
        verdict = "regressed"
    elif improved and regressed:
        verdict = "mixed"
    elif regressed:
        verdict = "regressed"
    elif (
        improved
        and required_state == "passed"
        and reliability == "passed"
        and quality["state"] in ("passed", "not_applicable")
        and predeclared
    ):
        verdict = "improved"
    else:
        verdict = "inconclusive"
    strength = (
        "indicative"
        if min(len(a["runs"]), len(b["runs"])) <= 1
        else (
            "replicated"
            if min(len(a["runs"]), len(b["runs"])) >= opt.min_runs
            and controlled
            and not a["reasons"]
            and not b["reasons"]
            else "moderate"
        )
    )
    first = next(iter(a["runs"] + b["runs"] + a["snapshots"] + b["snapshots"]), None)
    benchmark = first["fingerprint"]["workload"]["benchmark_id"] if first else None
    prefix = (
        benchmark
        if isinstance(benchmark, str) and re.fullmatch(r"[a-z][a-z0-9_.-]*", benchmark)
        else "unknown"
    )
    return dict(
        comparison_policy=policy,
        policy_sha256=policy_hash,
        baseline_key=(
            prefix + "-" + workload_key(first["fingerprint"]["workload"])[:16]
            if first
            else None
        ),
        workload=deepcopy(first["fingerprint"]["workload"]) if first else None,
        variant_diff=diffs,
        quality_gate=quality,
        reliability_gate=dict(
            state=reliability,
            baseline=a["counts"],
            candidate=b["counts"],
            reasons=sorted(set(rel_reasons)),
        ),
        required_gate=dict(state=required_state, missing_metrics=missing),
        metrics=metrics,
        attempts=dict(baseline=a["attempts"], candidate=b["attempts"]),
        excluded_runs=a["excluded"] + b["excluded"],
        policy_predeclared=predeclared,
        verdict=verdict,
        strength=strength,
        lookup_status="not_requested",
        reasons=sorted(set(reasons)),
        seeds=dict(quality=quality_seed, performance=seeds),
    )


def compare_groups(
    baseline: dict[str, ResolvedGroup],
    candidate: dict[str, ResolvedGroup],
    *,
    options: CompareOptions,
    options_by_group: Mapping[str, CompareOptions] | None = None,
    _registry_keys: Mapping[str, str] | None = None,
) -> dict:
    """Compute gates and summary; Task7 adds immutable input/archive metadata."""
    groups = {}
    identities = {}
    owners = {}
    methods = set()
    for name, key in (_registry_keys or {}).items():
        if name not in baseline:
            raise ValueError("invalid_registry_alias")
        numeric = _account(baseline[name], "baseline", name)["runs"]
        if not numeric:
            raise ValueError("invalid_registry_alias")
        work = numeric[0]["fingerprint"]["workload"]
        if key != str(work["benchmark_id"]) + "-" + workload_key(work)[:16]:
            raise ValueError("invalid_registry_alias")
    for side in (baseline, candidate):
        for name, group in side.items():
            for item in group.inputs:
                if not isinstance(item.snapshot, dict):
                    raise ValueError("invalid_snapshot_input")
                run_id = _identifier(item.snapshot.get("run_id"))
                digest = sha256_json(item.snapshot)
                if run_id in identities and identities[run_id] != digest:
                    raise ValueError("conflicting_run_identity")
                if run_id in owners and owners[run_id] != name:
                    # A registry snapshot can be reused by multiple workload aliases.
                    shared = (
                        side is baseline
                        and _registry_keys
                        and _registry_keys.get(name) is not None
                        and _registry_keys.get(name)
                        == _registry_keys.get(owners[run_id])
                    )
                    if not shared:
                        raise ValueError("conflicting_run_combination")
                identities[run_id] = digest
                owners[run_id] = name
    for name in sorted(baseline.keys() | candidate.keys()):
        _identifier(name)
        a, b = baseline.get(name), candidate.get(name)
        empty = ResolvedGroup((), (), 0, None)
        opt = _options(
            a or empty, b or empty, (options_by_group or {}).get(name) or options
        )
        methods.add(opt.method_version)
        row = _compare(a or empty, b or empty, name, opt)
        if a is None or b is None:
            row["verdict"] = "inconclusive"
            row["reasons"].append("missing_combination")
        groups[name] = row
    if len(methods) > 1:
        raise ValueError("mixed_method_versions")
    verdicts = {g["verdict"] for g in groups.values()}
    total = "invalid"
    if verdicts:
        if "quality_regression" in verdicts:
            total = "quality_regression"
        elif "invalid" in verdicts:
            total = "invalid"
        elif "incomparable" in verdicts:
            total = "incomparable"
        elif "mixed" in verdicts or {"improved", "regressed"} <= verdicts:
            total = "mixed"
        elif "regressed" in verdicts:
            total = "regressed"
        elif "inconclusive" in verdicts:
            total = "inconclusive"
        else:
            total = "improved"
    policies = [g["comparison_policy"] for g in groups.values()]
    policy = (
        policies[0] if policies and all(p == policies[0] for p in policies) else None
    )
    versions = {
        s.snapshot["created_from"]["extractor_version"]
        for g in (*baseline.values(), *candidate.values())
        for s in g.inputs
    }
    return dict(
        comparison_policy=deepcopy(policy),
        policy_sha256=sha256_json(policy) if policy else None,
        method_versions=dict(
            snapshot=next(iter(versions)) if len(versions) == 1 else "mixed",
            quality=QUALITY_METHOD,
            latency=LATENCY_METHOD,
            platform=__version__
            + "+"
            + (next(iter(methods)) if methods else options.method_version),
        ),
        combinations=groups,
        total_verdict=total,
    )


def run_compare(
    baseline_paths: Sequence[Path],
    candidate_paths: Sequence[Path],
    *,
    cwd: Path,
    options: CompareOptions,
    against_baseline: bool = False,
    baseline_dir: Path | None = None,
    confirm_of: Path | None = None,
) -> Path:
    """Freeze an offline comparison; archive IO is isolated from this kernel."""
    from .archive import run_compare as run

    return run(
        baseline_paths,
        candidate_paths,
        cwd=cwd,
        options=options,
        against_baseline=against_baseline,
        baseline_dir=baseline_dir,
        confirm_of=confirm_of,
    )


def recompute_comparison(compare_dir: Path) -> dict:
    """Recompute from hash-verified local evidence only."""
    from .archive import recompute_comparison as recompute

    return recompute(compare_dir)


def validate_confirmation(
    discovery_dir: Path,
    candidate_groups: dict[str, ResolvedGroup],
    *,
    options: CompareOptions,
) -> dict:
    """Validate fresh candidate evidence against a frozen discovery."""
    from .archive import validate_confirmation as validate

    return validate(discovery_dir, candidate_groups, options=options)
