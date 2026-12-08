"""Self-contained comparison archives; no deployment or registry mutation."""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid

from .compare import (
    CompareOptions,
    ResolvedGroup,
    SnapshotInput,
    _account,
    _comparability,
    _controlled,
    _identifier,
    _options,
    compare_groups,
    resolve_inputs,
)
from .schema import canonical_json, sha256_json, validate_definition, validate_document
from .stats import QUALITY_METHOD, LATENCY_METHOD

_GROUPS = "inputs/groups.json"
_IDENTITY = ("compare_id", "role", "started_at", "completed_at", "confirmation_of")
_COMPUTED = (
    "comparison_policy",
    "policy_sha256",
    "method_versions",
    "combinations",
    "total_verdict",
)


def _now():
    return datetime.now(timezone.utc)


def _time(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError
        return stamp
    except (AttributeError, TypeError, ValueError, OverflowError):
        raise ValueError("invalid_comparison_time") from None


def _json(data):
    def pairs(items):
        value = dict(items)
        if len(value) != len(items):
            raise ValueError("duplicate_json_key")
        return value

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=pairs)
        canonical_json(value)
        return value
    except (UnicodeError, ValueError, TypeError):
        raise ValueError("invalid_comparison_input") from None


def _bytes(value):
    return (canonical_json(value) + "\n").encode("utf-8")


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _path(root, relative):
    validate_definition(relative, "deployment-context.schema.json", "archive_path")
    if any(p in ("", ".", "..") for p in relative.split("/")) or "\\" in relative:
        raise ValueError("archive_path_escape")
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("archive_path_escape")
    if any(
        p.is_symlink()
        for p in (path, *path.parents)
        if p != root and p.is_relative_to(root)
    ):
        raise ValueError("archive_path_escape")
    return path


def _read(root, relative):
    try:
        return _path(root, relative).read_bytes()
    except OSError:
        raise ValueError("comparison_input_unavailable") from None


def _pack_options(options):
    fields = options._fields()
    # Policy hashes omit false, but replay must distinguish denial from inheritance.
    if "allow_unrevisioned_models" in options._explicit_fields:
        fields["allow_unrevisioned_models"] = options.allow_unrevisioned_models
    return {
        **fields,
        "required_metrics": list(options.required_metrics),
        "primary_metrics": list(options.primary_metrics),
        "method_version": options.method_version,
    }


def _unpack_options(value):
    if (
        not isinstance(value, dict)
        or value.keys() - {"allow_unrevisioned_models"} != _pack_options(CompareOptions()).keys()
    ):
        raise ValueError("invalid_archived_options")
    value = deepcopy(value)
    for name in ("required_metrics", "primary_metrics"):
        if not isinstance(value[name], list):
            raise ValueError("invalid_archived_options")
        value[name] = tuple(value[name])
    return CompareOptions(**value)


def _pack_groups(groups):
    return {
        name: dict(
            run_ids=[x.snapshot["run_id"] for x in g.inputs],
            attempts=deepcopy(list(g.attempts)),
            planned_count=g.planned_count,
            comparison_policy=deepcopy(g.comparison_policy),
        )
        for name, g in groups.items()
    }


def _unpack_groups(value, snapshots, *, shared_keys=None):
    if not isinstance(value, dict):
        raise ValueError("invalid_group_manifest")
    groups, assigned, owners = {}, {}, {}

    def shared(previous, name):
        return previous == name or bool(
            shared_keys
            and shared_keys.get(name) is not None
            and shared_keys.get(previous) == shared_keys[name]
        )

    for name, row in value.items():
        _identifier(name)
        if not isinstance(row, dict) or set(row) != {
            "run_ids",
            "attempts",
            "planned_count",
            "comparison_policy",
        }:
            raise ValueError("invalid_group_manifest")
        ids = row["run_ids"]
        if (
            not isinstance(ids, list)
            or any(not isinstance(i, str) for i in ids)
            or len(set(ids)) != len(ids)
        ):
            raise ValueError("invalid_group_manifest")
        if not set(ids) <= snapshots.keys() or any(
            run_id in assigned and not shared(assigned[run_id], name) for run_id in ids
        ):
            raise ValueError("invalid_group_membership")
        assigned.update({run_id: name for run_id in ids})
        if (
            type(row["planned_count"]) is not int
            and row["planned_count"] is not None
            or isinstance(row["planned_count"], int)
            and row["planned_count"] < 0
        ):
            raise ValueError("invalid_planned_count")
        if not isinstance(row["attempts"], list):
            raise ValueError("invalid_group_manifest")
        for attempt in row["attempts"]:
            validate_definition(attempt, "deployment-context.schema.json", "attempt")
            if attempt["combination"] != name or not shared(
                owners.get(attempt["run_id"], name), name
            ):
                raise ValueError("attempt_combination_mismatch")
            owners[attempt["run_id"]] = name
        if row["comparison_policy"] is not None:
            validate_definition(
                row["comparison_policy"], "compare-result.schema.json", "policy"
            )
        groups[name] = ResolvedGroup(
            tuple(snapshots[i] for i in ids),
            tuple(deepcopy(row["attempts"])),
            row["planned_count"],
            deepcopy(row["comparison_policy"]),
        )
    if assigned.keys() != snapshots.keys():
        raise ValueError("unassigned_snapshot")
    return groups


def _safe_snapshot(snapshot):
    # Native extractors hash business identifiers; ordinal synthetic IDs are public.
    def anonymous(value):
        return value is None or re.fullmatch(
            r"sha256-[a-f0-9]{64}|(?:case|sample|category)-[0-9]+|sample|category",
            value,
        )

    quality = snapshot["quality"]
    identifiers = list(quality.get("cases", {})) + list(quality.get("groups", {}))
    identifiers.extend(
        v for group in quality.get("groups", {}).values() for v in group.values()
    )
    from .snapshot import _label

    if any(not anonymous(v) for v in identifiers) or any(
        v is not None and _label(v) is None
        for v in snapshot["fingerprint"]["variant"]["versions"].values()
    ):
        raise ValueError("unsafe_snapshot_metadata")


def _safe_evidence(value, path, candidate_ids):
    from .findings import _STAGES, _BOTTLENECK_EXPERIMENT

    validate_document(value, "findings.schema.json")
    if (
        path != "inputs/evidence/" + sha256_json(value) + ".json"
        or value["scope"] != "run"
        or value["role"] is not None
        or value["source"]["compare_id"] is not None
        or len(value["source"]["run_ids"]) != 1
        or not set(value["source"]["run_ids"]) <= candidate_ids
    ):
        raise ValueError("invalid_evidence_reference")
    for row in value["findings"]:
        subject, observation = row["subject"], row["observation"]
        stage = subject["stage"]
        if (
            row["kind"] != "bottleneck_candidate"
            or subject["target"] != "memory"
            or subject["phase"] not in ("ingest", "recall", "drain")
            or subject["metric"] != "p95_ms"
            or not (
                stage in _STAGES
                or isinstance(stage, str)
                and re.fullmatch(r"sha256-[a-f0-9]{64}", stage)
            )
            or row["next_experiment"] != _BOTTLENECK_EXPERIMENT
            or observation["baseline"] is not None
            or observation["delta_rel"] is not None
            or observation["ci95"] is not None
            or observation["unit"] != "ms"
            or observation["candidate"] is None
            or observation["candidate"] < 0
            or row["confidence"] not in ("supported", "hypothesis")
            or any(
                e["path"] != "reports/profiling_analysis.json"
                or re.fullmatch(r"/bottleneck_candidates/[0-9]+", e["pointer"]) is None
                for e in row["evidence"]
            )
        ):
            raise ValueError("invalid_evidence_reference")


def _load_archive(directory):
    root = Path(directory).resolve()
    blobs = {"compare.json": _read(root, "compare.json")}
    document = _json(blobs["compare.json"])
    validate_document(document, "compare-result.schema.json")
    if _time(document["completed_at"]) < _time(document["started_at"]):
        raise ValueError("invalid_comparison_time")
    snapshots = {}

    def asset(path, digest, *, semantic=False):
        if path in blobs or not path.startswith("inputs/"):
            raise ValueError("duplicate_input_path")
        data = _read(root, path)
        value = _json(data)
        observed = sha256_json(value) if semantic else _sha(data)
        if observed != digest:
            raise ValueError("comparison_input_hash_mismatch")
        blobs[path] = data
        return value

    for side in ("baseline", "candidate"):
        snapshots[side] = {}
        for ref in document["inputs"][side]:
            if (
                not ref["path"].startswith("inputs/" + side + "/")
                or ref["run_id"] in snapshots[side]
            ):
                raise ValueError("invalid_snapshot_reference")
            value = asset(ref["path"], ref["snapshot_sha256"], semantic=True)
            validate_document(value, "metric-snapshot.schema.json")
            _safe_snapshot(value)
            if value["run_id"] != ref["run_id"]:
                raise ValueError("conflicting_run_identity")
            snapshots[side][value["run_id"]] = SnapshotInput(
                value, ref["path"], ref["snapshot_sha256"]
            )
    for key, ref in document["inputs"]["baseline_registry"].items():
        if ref["path"] != "inputs/baseline_registry/" + key + ".json":
            raise ValueError("invalid_registry_reference")
        value = asset(ref["path"], ref["sha256"])
        validate_document(value, "baseline.schema.json")
        for entry in [value["current"], *value["history"]]:
            for snapshot in entry["snapshots"]:
                _safe_snapshot(snapshot)
        if value["key"] != key or value["policy_sha256"] != sha256_json(
            value["comparison_policy"]
        ):
            raise ValueError("invalid_registry_reference")
    metadata = None
    for ref in document["inputs"]["evidence"]:
        value = asset(ref["path"], ref["sha256"])
        if ref["path"] == _GROUPS:
            metadata = value
        else:
            _safe_evidence(value, ref["path"], snapshots["candidate"].keys())
    if (
        not isinstance(metadata, dict)
        or set(metadata)
        not in (
            {"schema", "baseline", "candidate", "options", "identity"},
            {"schema", "baseline", "candidate", "options", "identity", "lookup"},
        )
        or metadata["schema"] != "comparison-groups/1"
    ):
        raise ValueError("missing_group_manifest")
    if metadata["identity"] != {k: document[k] for k in _IDENTITY}:
        raise ValueError("comparison_identity_mismatch")
    lookup = metadata.get("lookup")
    if lookup is not None and not isinstance(lookup, dict):
        raise ValueError("invalid_baseline_lookup")
    shared_keys = {
        name: document["combinations"][name]["baseline_key"]
        for name, status in (lookup or {}).items()
        if status == "found" and name in document["combinations"]
    }
    groups = {
        side: _unpack_groups(
            metadata[side],
            snapshots[side],
            shared_keys=shared_keys if side == "baseline" else None,
        )
        for side in ("baseline", "candidate")
    }
    names = groups["baseline"].keys() | groups["candidate"].keys()
    if (
        not isinstance(metadata["options"], dict)
        or metadata["options"].keys() != names
        or document["combinations"].keys() != names
    ):
        raise ValueError("invalid_group_manifest")
    options = {
        name: _unpack_options(value) for name, value in metadata["options"].items()
    }
    lookup = metadata.get("lookup")
    if lookup is not None:
        from .baseline import _validate, _group

        if not isinstance(lookup, dict) or lookup.keys() != groups["candidate"].keys():
            raise ValueError("invalid_baseline_lookup")
        used = set()
        for name, status in lookup.items():
            row = document["combinations"][name]
            key = row["baseline_key"]
            if status not in ("found", "no_baseline") or row["lookup_status"] != status:
                raise ValueError("invalid_baseline_lookup")
            if status == "no_baseline":
                if (
                    name in groups["baseline"]
                    or key in document["inputs"]["baseline_registry"]
                ):
                    raise ValueError("invalid_baseline_lookup")
                continue
            ref = document["inputs"]["baseline_registry"].get(key)
            if ref is None or name not in groups["baseline"]:
                raise ValueError("invalid_baseline_lookup")
            registry = _validate(_json(blobs[ref["path"]]), key)
            expected = _group(registry, name)
            if _pack_groups({name: expected}) != _pack_groups(
                {name: groups["baseline"][name]}
            ) or sorted(x.snapshot_sha256 for x in expected.inputs) != sorted(
                x.snapshot_sha256 for x in groups["baseline"][name].inputs
            ):
                raise ValueError("baseline_input_mismatch")
            used.add(key)
        if used != document["inputs"]["baseline_registry"].keys():
            raise ValueError("invalid_baseline_lookup")
    elif any(
        row["lookup_status"] != "not_requested"
        for row in document["combinations"].values()
    ):
        raise ValueError("missing_baseline_lookup")
    if (
        document["method_versions"]["quality"] != QUALITY_METHOD
        or document["method_versions"]["latency"] != LATENCY_METHOD
    ):
        raise ValueError("unsupported_comparison_method")
    if document["role"] == "confirmation":
        ref = document["confirmation_of"]
        if ref["path"] != "inputs/discovery/compare.json":
            raise ValueError("invalid_discovery_reference")
        data = _read(root, ref["path"])
        old = _json(data)
        validate_document(old, "compare-result.schema.json")
        if (
            _sha(data) != ref["sha256"]
            or old["role"] != "discovery"
            or old["compare_id"] != ref["compare_id"]
            or old["completed_at"] != ref["completed_at"]
        ):
            raise ValueError("invalid_discovery_reference")
        old_doc, old_groups, old_options, old_blobs = _load_archive(
            root / "inputs/discovery"
        )
        _assert_computed(old_doc, old_groups, old_options)
        if _pack_groups(groups["baseline"]) != _pack_groups(old_groups["baseline"]) or {
            k: v["sha256"] for k, v in document["inputs"]["baseline_registry"].items()
        } != {
            k: v["sha256"] for k, v in old_doc["inputs"]["baseline_registry"].items()
        }:
            raise ValueError("confirmation_baseline_mismatch")
        old_hashes = sorted(
            x.snapshot_sha256 for g in old_groups["baseline"].values() for x in g.inputs
        )
        if old_hashes != sorted(
            x.snapshot_sha256 for g in groups["baseline"].values() for x in g.inputs
        ):
            raise ValueError("confirmation_baseline_mismatch")
        _confirmation_constraints(
            old_doc,
            old_groups,
            old_options,
            groups["candidate"],
            options,
            completed_before=_time(document["completed_at"]),
        )
        blobs.update(
            {"inputs/discovery/" + path: data for path, data in old_blobs.items()}
        )
    return document, groups, options, blobs


def _registry_key(group, name):
    from .baseline import _lookup_key

    return _lookup_key(group, name)


def _apply_lookup(document, lookup):
    for name, status in (lookup or {}).items():
        document["combinations"][name]["lookup_status"] = status
        if status == "no_baseline":
            row = document["combinations"][name]
            row["reasons"] = sorted(set(row["reasons"] + ["no_baseline"]))
    return document


def _assert_computed(document, groups, options):
    calculated = compare_groups(
        groups["baseline"],
        groups["candidate"],
        options=CompareOptions(),
        options_by_group=options,
        _registry_keys={
            name: row["baseline_key"]
            for name, row in document["combinations"].items()
            if row["lookup_status"] == "found"
        },
    )
    _apply_lookup(
        calculated,
        {name: row["lookup_status"] for name, row in document["combinations"].items()},
    )
    # Package provenance is retained; the gate algorithm suffix must still match.
    if (
        calculated["method_versions"]["platform"].rsplit("+", 1)[-1]
        != document["method_versions"]["platform"].rsplit("+", 1)[-1]
    ):
        raise ValueError("unsupported_comparison_method")
    calculated["method_versions"]["platform"] = document["method_versions"]["platform"]
    if any(calculated[k] != document[k] for k in _COMPUTED):
        raise ValueError("comparison_result_mismatch")
    return calculated


def recompute_comparison(compare_dir: Path) -> dict:
    document, groups, options, _ = _load_archive(compare_dir)
    calculated = _assert_computed(document, groups, options)
    return {**document, **calculated}


def _confirmation_constraints(
    document, old_groups, old_options, candidates, new_options, *, completed_before
):
    if (
        document["role"] != "discovery"
        or candidates.keys() != document["combinations"].keys()
    ):
        raise ValueError("invalid_confirmation_groups")
    previous_ids = {
        a["run_id"]
        for side in old_groups.values()
        for g in side.values()
        for a in g.attempts
    }
    previous_ids.update(
        x.snapshot["run_id"]
        for side in old_groups.values()
        for g in side.values()
        for x in g.inputs
    )
    cutoff = _time(document["completed_at"])
    for name, candidate in candidates.items():
        old = old_groups["candidate"].get(name)
        if old is None:
            raise ValueError("missing_discovery_variant")
        policy = document["combinations"][name]["comparison_policy"]
        selected = new_options[name]
        if (
            not policy
            or selected.policy() != policy
            or selected.method_version != old_options[name].method_version
            or candidate.comparison_policy not in (None, policy)
        ):
            raise ValueError("confirmation_policy_mismatch")
        a, b = _account(old, "candidate", name), _account(candidate, "candidate", name)
        if (
            len(b["runs"]) < selected.min_runs
            or not a["preparation_verified"]
            or not b["preparation_verified"]
            or not a["runs"]
            or not all(_controlled(s, policy) for s in a["runs"] + b["runs"])
        ):
            raise ValueError("confirmation_controls_unverified")
        for snapshot in a["runs"] + b["runs"]:
            if snapshot["execution"]["declared_policy_sha256"] != sha256_json(policy):
                raise ValueError("confirmation_policy_mismatch")
            variant = snapshot["fingerprint"]["variant"]
            if (
                not variant["deployment_config_sha256"]
                or not variant["config_hashes"]
                or not variant["image_ids"]
            ):
                raise ValueError("confirmation_variant_unverified")
        for snapshot in b["runs"]:
            execution = snapshot["execution"]
            if (
                execution["started_at"] is None
                or execution["ended_at"] is None
                or not cutoff
                < _time(execution["started_at"])
                <= _time(execution["ended_at"])
                <= completed_before
            ):
                raise ValueError("confirmation_run_not_completed")
        drift, _ = _comparability(a["runs"], b["runs"])
        if drift or any(
            s["fingerprint"]["variant"] != a["runs"][0]["fingerprint"]["variant"]
            for s in b["runs"]
        ):
            raise ValueError("confirmation_variant_mismatch")
        snapshots = {x.snapshot["run_id"]: x.snapshot for x in candidate.inputs}
        for attempt in b["attempts"]:
            if attempt["run_id"] in previous_ids:
                raise ValueError("confirmation_reused_run")
            snapshot = snapshots.get(attempt["run_id"])
            starts = [
                value
                for value in (
                    attempt["started_at"],
                    snapshot["execution"]["started_at"] if snapshot else None,
                )
                if value is not None
            ]
            if not starts or any(
                not cutoff < _time(value) <= completed_before for value in starts
            ):
                raise ValueError("confirmation_not_fresh")
            ends = (
                attempt["ended_at"],
                snapshot["execution"]["ended_at"] if snapshot else None,
            )
            if any(
                ended is not None
                and (
                    not cutoff < _time(ended) <= completed_before
                    or any(_time(value) > _time(ended) for value in starts)
                )
                for ended in ends
            ):
                raise ValueError("confirmation_run_not_completed")


def validate_confirmation(
    discovery_dir: Path,
    candidate_groups: dict[str, ResolvedGroup],
    *,
    options: CompareOptions,
) -> dict:
    document, groups, old_options, blobs = _load_archive(discovery_dir)
    _assert_computed(document, groups, old_options)
    selected = {}
    for name, row in document["combinations"].items():
        policy = row["comparison_policy"]
        if policy is None:
            raise ValueError("confirmation_policy_missing")
        frozen = ResolvedGroup((), (), 0, policy)
        selected[name] = _options(frozen, frozen, options)
    _confirmation_constraints(
        document,
        groups,
        old_options,
        candidate_groups,
        selected,
        completed_before=_now(),
    )
    return dict(
        discovery=document,
        baseline_groups=groups["baseline"],
        options_by_group=selected,
        files=blobs,
    )


def _persist_missing(groups):
    for group in groups.values():
        for item in group.inputs:
            path = Path(item.source_ref)
            run = path.parent.parent
            if (
                not path.resolve().is_relative_to(run.resolve())
                or path.is_symlink()
                or path.parent.is_symlink()
            ):
                raise ValueError("archive_path_escape")
            if path.exists():
                continue
            validate_document(item.snapshot, "metric-snapshot.schema.json")
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".snapshot-", dir=path.parent)
            temporary = Path(temporary)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(_bytes(item.snapshot))
                try:
                    # Atomic creation without replacing another writer's snapshot.
                    os.link(temporary, path)
                except FileExistsError:
                    if _json(path.read_bytes()) != item.snapshot:
                        raise ValueError("snapshot_changed_during_comparison") from None
            finally:
                temporary.unlink()


def _candidate_evidence(groups):
    from .findings import build_run_findings

    documents, blobs = [], {}
    for name, group in groups.items():
        usable = {s["run_id"] for s in _account(group, "candidate", name)["runs"]}
        for item in group.inputs:
            if item.snapshot["run_id"] not in usable:
                continue
            root = Path(item.source_ref).parent.parent
            path = root / "reports/findings.json"
            if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
                continue
            try:
                saved = _json(path.read_bytes())
                validate_document(saved, "findings.schema.json")
                if saved != build_run_findings(root, item.snapshot) or saved["source"][
                    "run_ids"
                ] != [item.snapshot["run_id"]]:
                    continue
            except (ValueError, OSError):
                continue
            # Only bottleneck rows are needed for cross-run evidence; do not copy
            # unrelated free-text fields from single-run findings into shared inputs.
            saved = deepcopy(saved)
            saved["findings"] = [
                r for r in saved["findings"] if r["kind"] == "bottleneck_candidate"
            ]
            if not saved["findings"]:
                continue
            relative = "inputs/evidence/" + sha256_json(saved) + ".json"
            _safe_evidence(saved, relative, usable)
            blobs[relative] = _bytes(saved)
            documents.append(saved)
    return documents, blobs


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
    from .findings import build_compare_findings
    from .report import render_compare_html

    cwd = Path(cwd).resolve()
    started = _now().isoformat().replace("+00:00", "Z")
    if not candidate_paths:
        raise ValueError("candidate_required")
    if confirm_of is None and baseline_dir is not None and not against_baseline:
        raise ValueError("baseline_dir_requires_lookup")
    if against_baseline and baseline_paths:
        raise ValueError("explicit_baseline_with_lookup")
    if confirm_of is not None and (baseline_paths or baseline_dir is not None):
        raise ValueError("confirmation_baseline_fixed")
    candidate = resolve_inputs(candidate_paths, cwd=cwd)
    if not candidate:
        raise ValueError("candidate_required")
    confirmed = None
    lookup, registry_files = None, {}
    if confirm_of is not None:
        path = Path(confirm_of)
        if not path.is_absolute():
            path = cwd / path
        confirmed = validate_confirmation(path, candidate, options=options)
        baseline = confirmed["baseline_groups"]
        selected = confirmed["options_by_group"]
        old_lookup = {
            name: row["lookup_status"]
            for name, row in confirmed["discovery"]["combinations"].items()
        }
        if any(status != "not_requested" for status in old_lookup.values()):
            lookup = old_lookup
    elif against_baseline:
        from .baseline import _lookup

        baseline, selected, registry_files, lookup = _lookup(
            candidate, cwd=cwd, directory=baseline_dir, options=options
        )
    else:
        if not baseline_paths:
            raise ValueError("baseline_required")
        baseline = resolve_inputs(baseline_paths, cwd=cwd)
        if not baseline:
            raise ValueError("baseline_required")
        empty = ResolvedGroup((), (), 0, None)
        selected = {
            name: _options(
                baseline.get(name, empty), candidate.get(name, empty), options
            )
            for name in baseline.keys() | candidate.keys()
        }
    computed = compare_groups(
        baseline,
        candidate,
        options=options,
        options_by_group=selected,
        _registry_keys={
            name: _registry_key(group, name)
            for name, group in baseline.items()
            if lookup and lookup.get(name) == "found"
        },
    )
    _apply_lookup(computed, lookup)
    for groups in (baseline, candidate):
        for group in groups.values():
            for item in group.inputs:
                _safe_snapshot(item.snapshot)
    _persist_missing(candidate)
    if confirmed is None and not against_baseline:
        _persist_missing(baseline)
    blobs, inputs = dict(registry_files), dict(
        baseline_registry={
            Path(path).stem: dict(path=path, sha256=_sha(data))
            for path, data in registry_files.items()
        },
        baseline=[],
        candidate=[],
        evidence=[],
    )
    for side, groups in (("baseline", baseline), ("candidate", candidate)):
        for name, group in sorted(groups.items()):
            for item in group.inputs:
                # Names are derived from contents, never from external locators.
                relative = "inputs/" + side + "/" + item.snapshot_sha256 + ".json"
                if relative not in blobs:
                    blobs[relative] = _bytes(item.snapshot)
                    inputs[side].append(
                        dict(
                            run_id=item.snapshot["run_id"],
                            path=relative,
                            snapshot_sha256=item.snapshot_sha256,
                        )
                    )
    identity = _now().strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid.uuid4().hex[:12]
    confirmation = None
    if confirmed:
        old = confirmed["discovery"]
        confirmation = dict(
            compare_id=old["compare_id"],
            completed_at=old["completed_at"],
            path="inputs/discovery/compare.json",
            sha256=_sha(confirmed["files"]["compare.json"]),
        )
    evidence, evidence_blobs = _candidate_evidence(candidate)
    blobs.update(evidence_blobs)
    if confirmed:
        old = confirmed["discovery"]
        blobs.update(
            {
                "inputs/discovery/" + path: data
                for path, data in confirmed["files"].items()
            }
        )
        for key, ref in old["inputs"]["baseline_registry"].items():
            relative = "inputs/baseline_registry/" + key + ".json"
            blobs[relative] = confirmed["files"][ref["path"]]
            inputs["baseline_registry"][key] = dict(path=relative, sha256=ref["sha256"])
    archive_identity = dict(
        compare_id=identity,
        role="confirmation" if confirmed else "discovery",
        started_at=started,
        completed_at=_now().isoformat().replace("+00:00", "Z"),
        confirmation_of=confirmation,
    )
    metadata = dict(
        identity=archive_identity,
        schema="comparison-groups/1",
        baseline=_pack_groups(baseline),
        candidate=_pack_groups(candidate),
        options={k: _pack_options(v) for k, v in selected.items()},
    )
    if lookup is not None:
        metadata["lookup"] = lookup
    blobs[_GROUPS] = _bytes(metadata)
    inputs["evidence"] = [
        dict(path=path, sha256=_sha(data))
        for path, data in sorted(blobs.items())
        if path == _GROUPS or path.startswith("inputs/evidence/")
    ]
    document = dict(
        schema="compare-result/1",
        **archive_identity,
        inputs=inputs,
        **computed,
    )
    validate_document(document, "compare-result.schema.json")
    findings = build_compare_findings(document, candidate_findings=evidence)
    page = render_compare_html(document, findings)
    root = cwd / "runs/comparisons"
    if not root.resolve().is_relative_to(cwd):
        raise ValueError("archive_path_escape")
    root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=root))
    try:
        for relative, data in {
            **blobs,
            "compare.json": _bytes(document),
            "findings.json": _bytes(findings),
            "compare_report.html": page.encode("utf-8"),
        }.items():
            path = _path(staging, relative)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        # Publication follows an actual replay of precisely the frozen bytes.
        recompute_comparison(staging)
        os.rename(staging, root / identity)
    except BaseException:
        shutil.rmtree(staging)
        raise
    return root / identity
