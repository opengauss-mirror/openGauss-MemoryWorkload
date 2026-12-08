"""Local per-key registry transactions; promotion is always explicitly requested."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import contextmanager, ExitStack
from copy import deepcopy
from fractions import Fraction
import os
from pathlib import Path
import re
import subprocess
import tempfile

from . import archive
from .compare import (
    CompareOptions,
    ResolvedGroup,
    SnapshotInput,
    _account,
    _comparability,
    _controlled,
    _complete_latency,
    _quality,
    _rate,
    resolve_inputs,
)
from .schema import sha256_json, validate_document
from .snapshot import workload_key


def resolve_baseline_dir(cwd: Path, explicit: Path | None = None) -> Path:
    value = (
        explicit
        if explicit is not None
        else os.environ.get("MEMORY_BENCH_BASELINE_DIR")
    )
    path = Path(value) if value else Path("baselines")
    return (path if path.is_absolute() else Path(cwd) / path).resolve()


def _key(workload):
    benchmark = workload["benchmark_id"]
    if not isinstance(benchmark, str) or not re.fullmatch(
        r"[a-z][a-z0-9_.-]*", benchmark
    ):
        raise ValueError("invalid_baseline_benchmark")
    return benchmark + "-" + workload_key(workload)[:16]


def _file(directory, key):
    if (
        not isinstance(key, str)
        or re.fullmatch(r"[a-z][a-z0-9_.-]*-[a-f0-9]{16}", key) is None
    ):
        raise ValueError("invalid_baseline_key")
    return archive._path(Path(directory).resolve(), key + ".json")


def _options(policy):
    if policy is None:
        raise ValueError("baseline_policy_required")
    return CompareOptions(
        **{
            **policy,
            "required_metrics": tuple(policy["required_metrics"]),
            "primary_metrics": tuple(policy["primary_metrics"]),
        }
    )


def _group(document, name):
    current = document["current"]
    return ResolvedGroup(
        tuple(
            SnapshotInput(
                deepcopy(s),
                "inputs/baseline_registry/" + document["key"] + ".json",
                sha256_json(s),
            )
            for s in current["snapshots"]
        ),
        tuple({**deepcopy(a), "combination": name} for a in current["attempts"]),
        len(current["attempts"]),
        deepcopy(document["comparison_policy"]),
    )


def _eligible(group, name, policy, *, completed_before=None):
    opt = _options(policy)
    facts = _account(group, "candidate", name)
    runs = facts["runs"]
    counts = facts["counts"]
    if (
        facts["reasons"]
        or not facts["preparation_verified"]
        or len(runs) < opt.min_runs
        or counts["system_failures"]
        or counts["unknown_failures"]
    ):
        raise ValueError("baseline_incomplete_runs")
    if _comparability(runs, [])[0]:
        raise ValueError("baseline_incomparable_runs")
    snapshots = {s["run_id"]: s for s in facts["snapshots"]}
    now = completed_before if completed_before is not None else archive._now()
    for attempt in facts["attempts"]:
        snapshot = snapshots.get(attempt["run_id"])
        execution = snapshot["execution"] if snapshot else {}
        starts = [
            archive._time(value)
            for value in (attempt["started_at"], execution.get("started_at"))
            if value is not None
        ]
        ends = [
            archive._time(value)
            for value in (attempt["ended_at"], execution.get("ended_at"))
            if value is not None
        ]
        if any(value > now for value in starts + ends) or any(
            end < start for end in ends for start in starts
        ):
            raise ValueError("baseline_run_not_completed")
    for snapshot in facts["snapshots"]:
        archive._safe_snapshot(snapshot)
    for snapshot in runs:
        variant = snapshot["fingerprint"]["variant"]
        work = snapshot["fingerprint"]["workload"]
        execution = snapshot["execution"]
        protocol = snapshot["protocol"]
        if (
            not _controlled(snapshot, policy)
            or protocol["execution"] != work["execution"]
            or not protocol["models"]
            or (
                protocol["measurement"]["source_policy"] != "auto"
                and protocol["measurement"]["source_policy"]
                != snapshot["performance"]["source"]
            )
            or not work["hardware_profile"]
            or work["model_mode"] == "mock-fixed"
            or not snapshot["created_from"]["files"].get(
                "records/deployment_context.json"
            )
            or not variant["deployment_config_sha256"]
            or not variant["image_ids"]
            or not variant["config_hashes"]
            or execution["declared_policy_sha256"] != sha256_json(policy)
        ):
            raise ValueError("baseline_controls_unverified")
        if (
            execution["started_at"] is None
            or execution["ended_at"] is None
            or not archive._time(execution["started_at"])
            <= archive._time(execution["ended_at"])
            <= now
        ):
            raise ValueError("baseline_run_not_completed")
    quality = _quality(runs, runs, opt, True, 0)
    # Force needs verified completeness, not a noninferiority claim against itself.
    if quality["state"] != "not_applicable" and quality["lower_bound"] is None:
        raise ValueError("baseline_quality_incomplete")
    for metric in opt.required_metrics:
        name_metric = metric.removesuffix(".p95_ms")
        if any(
            not _complete_latency(s["performance"]["metrics"].get(name_metric))
            or s["performance"]["metrics"][name_metric]["success_rate"] is None
            for s in runs
        ):
            raise ValueError("baseline_required_metrics_incomplete")
        rate = _rate(runs, name_metric, "success_rate")
        if rate is None or Fraction(str(rate)) < Fraction(str(opt.min_request_success)):
            raise ValueError("baseline_request_success")
    return facts


def _validate(document, key):
    validate_document(document, "baseline.schema.json")
    if document["key"] != key or _key(document["workload"]) != key:
        raise ValueError("baseline_key_mismatch")
    if document["policy_sha256"] != sha256_json(document["comparison_policy"]):
        raise ValueError("baseline_policy_hash_mismatch")
    facts = _eligible(
        _group(document, "registry"), "registry", document["comparison_policy"]
    )
    current = document["current"]
    if set(current["source_run_ids"]) != {a["run_id"] for a in current["attempts"]}:
        raise ValueError("baseline_source_mismatch")
    if any(
        s["fingerprint"]["workload"] != document["workload"]
        or s["fingerprint"]["variant"] != current["variant"]
        for s in facts["runs"]
    ):
        raise ValueError("baseline_identity_mismatch")
    for entry in document["history"]:
        if entry["policy_sha256"] != sha256_json(entry["comparison_policy"]):
            raise ValueError("baseline_policy_hash_mismatch")
        attempts = {row["run_id"]: row for row in entry["attempts"]}
        for snapshot in entry["snapshots"]:
            archive._safe_snapshot(snapshot)
            attempt = attempts.get(snapshot["run_id"])
            if attempt is None:
                raise ValueError("baseline_source_mismatch")
            if (
                snapshot["validity"]["valid"] is True
                and snapshot["execution"]["failure_kind"] is None
                and attempt["status"] in ("passed", "completed")
                and attempt["failure_kind"] is None
            ):
                if (
                    snapshot["fingerprint"]["workload"] != document["workload"]
                    or snapshot["fingerprint"]["variant"] != entry["variant"]
                ):
                    raise ValueError("baseline_identity_mismatch")
    return document


def _read_baseline(directory, key):
    path = _file(directory, key)
    if not path.exists():
        return None, None
    data = archive._read(path.parent, path.name)
    return _validate(archive._json(data), key), data


def load_baseline(directory: Path, key: str) -> dict | None:
    return _read_baseline(directory, key)[0]


def list_baselines(directory: Path) -> list[dict]:
    return [
        load_baseline(directory, path.stem)
        for path in sorted(Path(directory).glob("*.json"))
    ]


@contextmanager
def _lock(directory, key):
    import fcntl

    directory = Path(directory).resolve()
    _file(directory, key)
    directory.mkdir(parents=True, exist_ok=True)
    path = archive._path(directory, "." + key + ".lock")
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _write(directory, document):
    path = _file(directory, document["key"])
    _validate(document, document["key"])
    descriptor, name = tempfile.mkstemp(prefix=".baseline-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(archive._bytes(document))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def _reason(reason):
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1024:
        raise ValueError("promotion_reason_required")
    return reason


def _who():
    try:
        result = subprocess.run(
            ["git", "config", "user.name"], capture_output=True, text=True, check=False
        )
        name = result.stdout.strip() if result.returncode == 0 else ""
    except OSError:
        name = ""
    return name if re.fullmatch(r"[^@\r\n]{1,128}", name) else "unknown"


def _document(
    key, group, name, policy, current, reason, comparison=None, *, source_attempts=None
):
    facts = _eligible(group, name, policy)
    recorded_attempts = group.attempts if source_attempts is None else source_attempts
    entry = dict(
        snapshots=deepcopy(facts["snapshots"]),
        attempts=deepcopy(list(recorded_attempts)),
        variant=deepcopy(facts["runs"][0]["fingerprint"]["variant"]),
        promoted_by=_who(),
        promoted_at=archive._now().isoformat().replace("+00:00", "Z"),
        reason=reason,
        promotion_kind=(
            "confirmed_improvement"
            if comparison
            else "reset" if current else "initialization"
        ),
        forced=comparison is None,
        compare=comparison,
        source_run_ids=sorted(a["run_id"] for a in recorded_attempts),
    )
    history = deepcopy(current["history"]) if current else []
    if current:
        previous = deepcopy(current["current"])
        previous.update(
            comparison_policy=deepcopy(current["comparison_policy"]),
            policy_sha256=current["policy_sha256"],
        )
        for snapshot in previous["snapshots"]:
            for metric in snapshot["performance"]["metrics"].values():
                metric.pop("samples_ms", None)
                metric.pop("duration_count", None)
        history.append(previous)
    return dict(
        schema="baseline/1",
        key=key,
        workload=deepcopy(facts["runs"][0]["fingerprint"]["workload"]),
        comparison_policy=deepcopy(policy),
        policy_sha256=sha256_json(policy),
        current=entry,
        history=history,
    )


def force_promote(
    paths: Sequence[Path], *, cwd: Path, directory: Path, reason: str
) -> list[Path]:
    reason = _reason(reason)
    groups = resolve_inputs(paths, cwd=cwd)
    if not groups:
        raise ValueError("promotion_input_required")
    merged, source_attempts = {}, {}
    for name, group in groups.items():
        facts = _account(group, "candidate", name)
        if not facts["runs"]:
            raise ValueError("baseline_incomplete_runs")
        work = facts["runs"][0]["fingerprint"]["workload"]
        key = _key(work)
        policy = group.comparison_policy
        _options(policy)
        variant = facts["runs"][0]["fingerprint"]["variant"]
        source_attempts.setdefault(key, []).extend(deepcopy(group.attempts))
        if key in merged:
            old_name, old = merged[key]
            old_facts = _account(old, "candidate", old_name)
            if (
                policy != old.comparison_policy
                or variant != old_facts["runs"][0]["fingerprint"]["variant"]
            ):
                raise ValueError("ambiguous_baseline_key")
            group = ResolvedGroup(
                old.inputs + group.inputs,
                old.attempts
                + tuple({**a, "combination": old_name} for a in group.attempts),
                (
                    None
                    if old.planned_count is None or group.planned_count is None
                    else old.planned_count + group.planned_count
                ),
                policy,
            )
            name = old_name
        merged[key] = name, group
    expected = {
        key: data and archive._sha(data)
        for key in merged
        for _, data in [_read_baseline(directory, key)]
    }
    for name, group in merged.values():
        _eligible(group, name, group.comparison_policy)
    with ExitStack() as stack:
        for key in sorted(merged):
            stack.enter_context(_lock(directory, key))
        documents = []
        for key, (name, group) in sorted(merged.items()):
            current, data = _read_baseline(directory, key)
            if (archive._sha(data) if data is not None else None) != expected[key]:
                raise ValueError("stale_baseline")
            documents.append(
                _document(
                    key,
                    group,
                    name,
                    group.comparison_policy,
                    current,
                    reason,
                    source_attempts=source_attempts[key],
                )
            )
        for document in documents:
            _validate(document, document["key"])
        return [_write(directory, document) for document in documents]


def _promotion(compare_dir, combination):
    document, groups, options, _ = archive._load_archive(compare_dir)
    archive._assert_computed(document, groups, options)
    if document["role"] != "confirmation":
        raise ValueError("confirmation_required")
    names = document["combinations"]
    if combination is None:
        if len(names) != 1:
            raise ValueError("promotion_combination_required")
        combination = next(iter(names))
    if combination not in names:
        raise ValueError("unknown_combination")
    old, old_groups, old_options, _ = archive._load_archive(
        Path(compare_dir) / "inputs/discovery"
    )
    archive._assert_computed(old, old_groups, old_options)
    for doc, source in ((old, old_groups), (document, groups)):
        row = doc["combinations"][combination]
        if (
            row["verdict"] != "improved"
            or row["strength"] != "replicated"
            or not row["policy_predeclared"]
            or row["quality_gate"]["state"] not in ("passed", "not_applicable")
            or row["reliability_gate"]["state"] != "passed"
            or row["required_gate"]["state"] != "passed"
        ):
            raise ValueError("promotion_gates_not_passed")
        for side in ("baseline", "candidate"):
            _eligible(
                source[side][combination],
                combination,
                row["comparison_policy"],
                completed_before=archive._time(doc["completed_at"]),
            )
    row = document["combinations"][combination]
    key = row["baseline_key"]
    ref = document["inputs"]["baseline_registry"].get(key)
    if ref is not None and (
        row["lookup_status"] != "found"
        or old["combinations"][combination]["lookup_status"] != "found"
    ):
        raise ValueError("baseline_lookup_required")
    return dict(
        key=key,
        name=combination,
        group=groups["candidate"][combination],
        policy=row["comparison_policy"],
        expected=ref["sha256"] if ref else None,
        comparison=dict(
            compare_id=document["compare_id"],
            discovery_compare_id=old["compare_id"],
            verdict="improved",
            strength="replicated",
        ),
    )


def promote_compare(
    compare_dir: Path, *, directory: Path, combination: str | None, reason: str
) -> Path:
    reason = _reason(reason)
    prepared = _promotion(compare_dir, combination)
    key = prepared["key"]
    with _lock(directory, key):
        current, data = _read_baseline(directory, key)
        fresh = _promotion(compare_dir, combination)
        if (fresh["key"], fresh["expected"], fresh["comparison"]) != (
            key,
            prepared["expected"],
            prepared["comparison"],
        ):
            raise ValueError("comparison_changed_during_promotion")
        if (archive._sha(data) if data is not None else None) != fresh["expected"]:
            raise ValueError("stale_baseline")
        if current is not None and current["comparison_policy"] != fresh["policy"]:
            raise ValueError("baseline_policy_reset_required")
        return _write(
            directory,
            _document(
                key,
                fresh["group"],
                fresh["name"],
                fresh["policy"],
                current,
                reason,
                fresh["comparison"],
            ),
        )


def _lookup_key(group, name):
    facts = _account(group, "candidate", name)
    rows = facts["runs"] or facts["snapshots"]
    if not rows or any(
        not s["fingerprint"]["workload"]["hardware_profile"] for s in rows
    ):
        raise ValueError("hardware_profile_required")
    work = rows[0]["fingerprint"]["workload"]
    if any(s["fingerprint"]["workload"] != work for s in rows):
        raise ValueError("ambiguous_baseline_workload")
    return _key(work)


def _lookup(groups, *, cwd, directory, options):
    from .compare import _options as select

    directory = resolve_baseline_dir(cwd, directory)
    baseline, selected, files, lookup, records = {}, {}, {}, {}, {}
    empty = ResolvedGroup((), (), 0, None)
    for name, group in groups.items():
        key = _lookup_key(group, name)
        if key not in records:
            records[key] = _read_baseline(directory, key)
        record, data = records[key]
        lookup[name] = "found" if record is not None else "no_baseline"
        if record is not None:
            baseline[name] = _group(record, name)
            files["inputs/baseline_registry/" + key + ".json"] = data
        selected[name] = select(baseline.get(name, empty), group, options)
    return baseline, selected, files, lookup
