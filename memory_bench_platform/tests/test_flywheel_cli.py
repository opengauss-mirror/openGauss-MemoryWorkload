"""Self-contained comparisons and fresh candidate confirmations preserve evidence."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from flywheel_fixtures import native_run, put
from test_flywheel_compare import cohort, change, manifest, options
from memory_bench_platform.flywheel.compare import CompareOptions
from memory_bench_platform.flywheel.schema import canonical_json, validate_document
from memory_bench_platform.flywheel.snapshot import build_snapshot


def read(path):
    return json.loads(path.read_text())


def pair(root, *, latency=80, score=0.9):
    template = build_snapshot(native_run(root / "template"))
    a, b = cohort(template, "b"), cohort(template, "c", latency=latency, score=score)
    return manifest(root / "baseline", a), manifest(root / "candidate", b), template


def discovery(root, **kw):
    from memory_bench_platform.flywheel.compare import run_compare

    a, b, template = pair(root, **kw)
    return run_compare([a], [b], cwd=root, options=CompareOptions()), template


def fresh(root, template, compare_dir, *, prefix="fresh", count=3):
    completed = datetime.fromisoformat(
        read(compare_dir / "compare.json")["completed_at"].replace("Z", "+00:00")
    )
    started = (completed + timedelta(microseconds=1)).isoformat().replace("+00:00", "Z")
    ended = (completed + timedelta(microseconds=2)).isoformat().replace("+00:00", "Z")
    group = change(
        cohort(template, prefix, latency=80, count=count),
        lambda s: s["execution"].update(started_at=started, ended_at=ended),
    )
    group = replace(
        group,
        attempts=tuple(
            {**row, "started_at": started, "ended_at": ended} for row in group.attempts
        ),
    )
    return group


def assert_evidence(root, findings):
    validate_document(findings, "findings.schema.json")
    for row in findings["findings"]:
        for ref in row["evidence"]:
            path = root / ref["path"]
            assert path.resolve().is_relative_to(root.resolve()) and path.is_file()
            value = read(path)
            for token in ref["pointer"].split("/")[1:]:
                token = token.replace("~1", "/").replace("~0", "~")
                value = value[int(token)] if isinstance(value, list) else value[token]


def test_archive_recomputes_after_original_runs_are_removed(tmp_path):
    from memory_bench_platform.flywheel.compare import recompute_comparison

    directory, _ = discovery(tmp_path)
    saved = read(directory / "compare.json")
    validate_document(saved, "compare-result.schema.json")
    assert directory.parent == tmp_path / "runs/comparisons"
    assert saved["total_verdict"] == "improved" and saved["role"] == "discovery"
    assert saved["confirmation_of"] is None
    assert (
        saved["combinations"]["combo"]["metrics"]["step:memory:recall"]["p95_ms"][
            "candidate"
        ]
        == 80
    )
    for side in ("baseline", "candidate"):
        assert len(saved["inputs"][side]) == 3
        for item in saved["inputs"][side]:
            snapshot = read(directory / item["path"])
            assert snapshot["performance"]["metrics"]["step:memory:recall"][
                "samples_ms"
            ]
    shutil.rmtree(tmp_path / "baseline")
    shutil.rmtree(tmp_path / "candidate")
    shutil.rmtree(tmp_path / "template")
    assert recompute_comparison(directory) == saved
    assert str(tmp_path) not in canonical_json(saved)
    assert_evidence(directory, read(directory / "findings.json"))
    assert (directory / "compare_report.html").is_file()


@pytest.mark.parametrize(
    "target", ["baseline", "candidate", "evidence", "result", "method"]
)
def test_recompute_rejects_changed_frozen_inputs_or_results(tmp_path, target):
    from memory_bench_platform.flywheel.compare import recompute_comparison

    directory, _ = discovery(tmp_path)
    result = read(directory / "compare.json")
    if target in ("baseline", "candidate"):
        path = directory / result["inputs"][target][0]["path"]
        snapshot = read(path)
        snapshot["performance"]["metrics"]["step:memory:recall"]["samples_ms"] = [999]
        path.write_text(canonical_json(snapshot))
    elif target == "evidence":
        path = directory / result["inputs"]["evidence"][0]["path"]
        path.write_bytes(path.read_bytes() + b" ")
    elif target == "method":
        result["method_versions"]["quality"] = "unknown/v9"
        put(directory, "compare.json", result)
    else:
        result["combinations"]["combo"]["quality_gate"]["baseline_mean"] = 0.1
        put(directory, "compare.json", result)
    with pytest.raises(ValueError):
        recompute_comparison(directory)


@pytest.mark.parametrize(
    "path",
    [
        "../outside.json",
        "/outside.json",
        "https://private.example/snapshot.json",
        "inputs\\outside.json",
    ],
)
def test_recompute_rejects_nonlocal_manifest_paths(tmp_path, path):
    from memory_bench_platform.flywheel.compare import recompute_comparison

    directory, _ = discovery(tmp_path)
    result = read(directory / "compare.json")
    result["inputs"]["baseline"][0]["path"] = path
    put(directory, "compare.json", result)
    with pytest.raises(ValueError):
        recompute_comparison(directory)


def test_recompute_does_not_follow_external_input_symlinks(tmp_path):
    from memory_bench_platform.flywheel.compare import recompute_comparison

    directory, _ = discovery(tmp_path)
    doc = read(directory / "compare.json")
    path = directory / doc["inputs"]["baseline"][0]["path"]
    outside = tmp_path / "outside.json"
    outside.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(outside)
    with pytest.raises(ValueError):
        recompute_comparison(directory)


def test_missing_snapshot_is_persisted_without_reanalyzing_original_run(tmp_path):
    from memory_bench_platform.flywheel.compare import run_compare

    baseline, _, _ = pair(tmp_path)
    run = native_run(tmp_path / "missing")
    before = {
        str(p.relative_to(run)): p.read_bytes() for p in run.rglob("*") if p.is_file()
    }
    assert not (run / "reports/metric_snapshot.json").exists()
    directory = run_compare([baseline], [run], cwd=tmp_path, options=CompareOptions())
    assert (directory / "compare.json").is_file() and (
        run / "reports/metric_snapshot.json"
    ).is_file()
    assert all((run / p).read_bytes() == data for p, data in before.items())


def test_confirmation_copies_discovery_and_reuses_frozen_baseline(tmp_path):
    from memory_bench_platform.flywheel.compare import run_compare, recompute_comparison

    original, template = discovery(tmp_path)
    put(original, "unregistered-private.json", dict(secret="PRIVATE_MUST_NOT_COPY"))
    group = fresh(tmp_path, template, original)
    candidate = manifest(tmp_path / "confirm-candidate", group)
    confirmed = run_compare(
        [], [candidate], cwd=tmp_path, options=CompareOptions(), confirm_of=original
    )
    doc = read(confirmed / "compare.json")
    old = read(original / "compare.json")
    assert doc["role"] == "confirmation" and doc["total_verdict"] == "improved"
    link = doc["confirmation_of"]
    assert (
        link["compare_id"] == old["compare_id"]
        and link["completed_at"] == old["completed_at"]
    )
    assert link["path"].startswith("inputs/discovery/")
    assert read(confirmed / link["path"]) == old
    assert not list((confirmed / "inputs/discovery").rglob("unregistered-private.json"))
    assert [read(confirmed / x["path"]) for x in doc["inputs"]["baseline"]] == [
        read(original / x["path"]) for x in old["inputs"]["baseline"]
    ]
    shutil.rmtree(original)
    shutil.rmtree(tmp_path / "confirm-candidate")
    shutil.rmtree(tmp_path / "baseline")
    shutil.rmtree(tmp_path / "candidate")
    assert recompute_comparison(confirmed) == doc
    page = (confirmed / "compare_report.html").read_text()
    assert "新候选重复确认" in page and "共享基线" in page


@pytest.mark.parametrize(
    "bad",
    [
        "reuse",
        "equal_start",
        "old_start",
        "variant",
        "protocol",
        "policy",
        "few",
        "missing_time",
        "groups",
        "failed_reused",
    ],
)
def test_confirmation_rejects_changed_or_nonfresh_candidates(tmp_path, bad):
    from memory_bench_platform.flywheel.compare import run_compare

    original, template = discovery(tmp_path)
    group = fresh(
        tmp_path,
        template,
        original,
        prefix="c" if bad == "reuse" else "fresh",
        count=2 if bad == "few" else 3,
    )
    if bad in ("equal_start", "old_start", "missing_time"):
        value = (
            read(original / "compare.json")["completed_at"]
            if bad == "equal_start"
            else "2026-01-01T00:00:00Z" if bad == "old_start" else None
        )
        group = change(group, lambda s: s["execution"].update(started_at=value))
        group = replace(
            group, attempts=tuple({**r, "started_at": value} for r in group.attempts)
        )
    elif bad == "variant":
        group = change(
            group,
            lambda s: s["fingerprint"]["variant"]["image_ids"].update(
                memory="sha256:" + "b" * 64
            ),
        )
    elif bad == "protocol":
        from memory_bench_platform.flywheel.schema import sha256_json

        def changed(s):
            s["protocol"]["quality"]["prompt_sha256"] = "b" * 64
            s["fingerprint"]["workload"]["protocol_sha256"] = sha256_json(s["protocol"])

        group = change(group, changed)
    elif bad == "policy":
        group = replace(group, comparison_policy=options(quality_margin=0.05).policy())
    elif bad == "groups":
        group = replace(
            group, attempts=tuple({**r, "combination": "other"} for r in group.attempts)
        )
    elif bad == "failed_reused":
        group = replace(
            group,
            attempts=group.attempts
            + (
                {
                    **group.attempts[0],
                    "run_id": "c-0",
                    "round": 4,
                    "status": "failed",
                    "failure_kind": "harness_failure",
                },
            ),
            planned_count=4,
        )
    candidate = manifest(
        tmp_path / "confirm", group, repeat=group.planned_count, suite_rows=[]
    )
    with pytest.raises(ValueError):
        run_compare(
            [], [candidate], cwd=tmp_path, options=CompareOptions(), confirm_of=original
        )


def test_confirmation_cannot_override_frozen_policy_or_baseline(tmp_path):
    from memory_bench_platform.flywheel.compare import run_compare

    original, template = discovery(tmp_path)
    candidate = manifest(tmp_path / "confirm", fresh(tmp_path, template, original))
    with pytest.raises(ValueError):
        run_compare(
            [],
            [candidate],
            cwd=tmp_path,
            options=CompareOptions(quality_margin=0.05),
            confirm_of=original,
        )
    with pytest.raises(ValueError):
        run_compare(
            [tmp_path / "baseline"],
            [candidate],
            cwd=tmp_path,
            options=CompareOptions(),
            confirm_of=original,
        )


def test_confirmation_requires_untampered_discovery_inputs(tmp_path):
    from memory_bench_platform.flywheel.compare import run_compare

    original, template = discovery(tmp_path)
    doc = read(original / "compare.json")
    candidate = manifest(tmp_path / "confirm", fresh(tmp_path, template, original))
    (original / doc["inputs"]["baseline"][0]["path"]).write_text("{}")
    with pytest.raises(ValueError):
        run_compare(
            [], [candidate], cwd=tmp_path, options=CompareOptions(), confirm_of=original
        )


def test_cli_compares_and_fail_on_is_opt_in(tmp_path, capsys, monkeypatch):
    from memory_bench_platform.cli import main

    a, b, _ = pair(tmp_path, latency=120)
    monkeypatch.chdir(tmp_path)
    main(["compare", "--baseline", str(a), "--candidate", str(b)])
    directory = Path(capsys.readouterr().out.strip())
    assert read(directory / "compare.json")["total_verdict"] == "regressed"
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "compare",
                "--baseline",
                str(a),
                "--candidate",
                str(b),
                "--fail-on",
                "regressed,quality_regression,mixed",
            ]
        )
    assert exc.value.code == 3


def test_cli_returns_nonzero_for_invalid_inputs(tmp_path, monkeypatch):
    from memory_bench_platform.cli import main

    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        main(["compare", "--baseline", "missing", "--candidate", "missing"])
    assert exc.value.code == 2


def test_cli_default_valued_override_is_exploratory(tmp_path, capsys, monkeypatch):
    from memory_bench_platform.cli import main

    template = build_snapshot(native_run(tmp_path / "template"))
    policy = options(quality_margin=0.05).policy()
    a = manifest(tmp_path / "a", cohort(template, "b", policy=policy))
    b = manifest(
        tmp_path / "b", cohort(template, "c", score=0.87, latency=80, policy=policy)
    )
    monkeypatch.chdir(tmp_path)
    main(
        [
            "compare",
            "--baseline",
            str(a),
            "--candidate",
            str(b),
            "--quality-margin",
            ".01",
        ]
    )
    doc = read(Path(capsys.readouterr().out.strip()) / "compare.json")
    assert doc["comparison_policy"]["quality_margin"] == 0.01
    assert (
        doc["total_verdict"] == "quality_regression"
        and not doc["combinations"]["combo"]["policy_predeclared"]
    )


def test_confirmation_replays_frozen_per_key_registry_after_current_registry_changes(
    tmp_path,
):
    from memory_bench_platform.flywheel.compare import run_compare, recompute_comparison
    from memory_bench_platform.flywheel.schema import sha256_json
    from test_flywheel_schema import _documents, _history_entry

    original, template = discovery(tmp_path)
    doc = read(original / "compare.json")
    row = doc["combinations"]["combo"]
    registry = _documents()["baseline"]
    registry.update(
        key=row["baseline_key"],
        workload=row["workload"],
        comparison_policy=row["comparison_policy"],
        policy_sha256=row["policy_sha256"],
    )
    registry["current"].update(
        snapshots=[read(original / ref["path"]) for ref in doc["inputs"]["baseline"]],
        attempts=row["attempts"]["baseline"],
        source_run_ids=[ref["run_id"] for ref in doc["inputs"]["baseline"]],
    )
    registry["history"] = [_history_entry(registry)]
    for snapshot in registry["history"][0]["snapshots"]:
        for metric in snapshot["performance"]["metrics"].values():
            metric.pop("duration_count", None)
    validate_document(registry, "baseline.schema.json")
    path = "inputs/baseline_registry/" + registry["key"] + ".json"
    put(original, path, registry)
    doc["inputs"]["baseline_registry"] = {
        registry["key"]: dict(
            path=path, sha256=hashlib.sha256((original / path).read_bytes()).hexdigest()
        )
    }
    put(original, "compare.json", doc)
    # Task8 supplies registry lookup; its frozen manifest is already a Task7 input.
    current = tmp_path / "baselines"
    put(current, registry["key"] + ".json", registry)
    candidate = manifest(tmp_path / "confirm", fresh(tmp_path, template, original))
    confirmed = run_compare(
        [], [candidate], cwd=tmp_path, options=CompareOptions(), confirm_of=original
    )
    saved = read(confirmed / "compare.json")
    registry["current"]["snapshots"] = []
    registry["history"] = []
    put(current, registry["key"] + ".json", registry)
    shutil.rmtree(original)
    shutil.rmtree(tmp_path / "baseline")
    shutil.rmtree(tmp_path / "candidate")
    shutil.rmtree(tmp_path / "confirm")
    assert recompute_comparison(confirmed) == saved
    assert len(saved["inputs"]["baseline_registry"]) == 1


@pytest.mark.parametrize("bad", ["future", "missing_end", "reversed_end"])
def test_confirmation_requires_completed_candidate_time_evidence(tmp_path, bad):
    from memory_bench_platform.flywheel.compare import run_compare

    original, template = discovery(tmp_path)
    group = fresh(tmp_path, template, original)

    def times(s):
        if bad == "future":
            s["execution"].update(
                started_at="2099-01-01T00:00:00Z", ended_at="2099-01-01T00:00:01Z"
            )
        else:
            s["execution"]["ended_at"] = (
                None if bad == "missing_end" else "2026-01-01T00:00:00Z"
            )

    group = change(group, times)
    candidate = manifest(tmp_path / "confirm", group)
    with pytest.raises(ValueError):
        run_compare(
            [], [candidate], cwd=tmp_path, options=CompareOptions(), confirm_of=original
        )


def test_replay_preserves_original_attempt_conflict_evidence(tmp_path):
    from memory_bench_platform.flywheel.compare import run_compare, recompute_comparison

    a, _, template = pair(tmp_path)
    g = cohort(template, "conflict", latency=80)

    def fail(s):
        s["validity"].update(valid=False, excluded_reason="execution_failure")
        s["execution"]["failure_kind"] = "system_failure"

    broken = change(cohort(template, "failed", count=1), fail)
    g = replace(
        g,
        inputs=g.inputs + broken.inputs,
        attempts=g.attempts
        + (
            {
                **broken.attempts[0],
                "round": 4,
                "status": "failed",
                "failure_kind": "unknown_failure",
            },
        ),
        planned_count=4,
    )
    candidate = manifest(tmp_path / "conflict", g, repeat=4, suite_rows=[])
    directory = run_compare([a], [candidate], cwd=tmp_path, options=CompareOptions())
    doc = read(directory / "compare.json")
    assert "attempt_failure_mismatch" in doc["combinations"]["combo"]["reasons"]
    assert recompute_comparison(directory) == doc


def test_compare_output_cannot_escape_through_runs_symlink(tmp_path):
    from memory_bench_platform.flywheel.compare import run_compare

    a, b, _ = pair(tmp_path)
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    (tmp_path / "runs").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        run_compare([a], [b], cwd=tmp_path, options=CompareOptions())
    assert not list(outside.iterdir())


def test_failed_report_does_not_publish_partial_comparison(tmp_path, monkeypatch):
    from memory_bench_platform.flywheel.compare import run_compare

    a, b, _ = pair(tmp_path)

    def failed(*args):
        raise ValueError("render_failed")

    monkeypatch.setattr(
        "memory_bench_platform.flywheel.report.render_compare_html", failed
    )
    with pytest.raises(ValueError, match="render_failed"):
        run_compare([a], [b], cwd=tmp_path, options=CompareOptions())
    assert not list((tmp_path / "runs/comparisons").glob("*"))


def test_registry_lookup_without_match_is_inconclusive(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMORY_BENCH_BASELINE_DIR", raising=False)
    from memory_bench_platform.flywheel.compare import run_compare, recompute_comparison

    _, candidate, _ = pair(tmp_path)
    directory = run_compare(
        [], [candidate], cwd=tmp_path, options=CompareOptions(), against_baseline=True
    )
    document = read(directory / "compare.json")
    assert document["total_verdict"] == "inconclusive"
    assert document["combinations"]["combo"]["lookup_status"] == "no_baseline"
    assert recompute_comparison(directory) == document


def test_cli_module_exit_codes_and_repeated_path_arguments(tmp_path):
    a, b, _ = pair(tmp_path, latency=120)
    import os
    import memory_bench_platform

    package_root = Path(memory_bench_platform.__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONPATH": str(package_root)}
    command = [
        sys.executable,
        "-m",
        "memory_bench_platform.cli",
        "compare",
        "--baseline",
        str(a),
        "--baseline",
        str(a),
        "--candidate",
        str(b),
    ]
    normal = subprocess.run(
        command, cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert normal.returncode == 0, normal.stderr
    assert (
        len(read(Path(normal.stdout.strip()) / "compare.json")["inputs"]["baseline"])
        == 3
    )
    failed = subprocess.run(
        command + ["--fail-on", "regressed"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert failed.returncode == 3
    invalid = subprocess.run(
        command + ["--fail-on", "not_a_verdict"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert invalid.returncode == 2


def test_multiple_groups_keep_independent_policies_and_registry_hashes(tmp_path):
    from memory_bench_platform.flywheel.compare import run_compare, recompute_comparison
    from test_flywheel_schema import _documents, _history_entry

    template = build_snapshot(native_run(tmp_path / "template"))
    base_paths, candidate_paths = [], []
    for index, margin in enumerate((0.01, 0.05)):
        name = f"combo-{index}"
        policy = options(quality_margin=margin).policy()

        def named(group):
            group = replace(
                group,
                attempts=tuple({**a, "combination": name} for a in group.attempts),
            )
            if index:

                def hardware(s):
                    s["hardware"]["profile"] = "arm-other"
                    s["fingerprint"]["workload"]["hardware_profile"] = "arm-other"

                group = change(group, hardware)
            return group

        a = named(cohort(template, f"b{index}", policy=policy))
        b = named(cohort(template, f"c{index}", policy=policy, latency=80))
        base_paths.append(
            manifest(
                tmp_path / f"a{index}",
                a,
                suite_rows=[
                    dict(combination=name, run_id=x.snapshot["run_id"], status="passed")
                    for x in a.inputs
                ],
            )
        )
        candidate_paths.append(
            manifest(
                tmp_path / f"c{index}",
                b,
                suite_rows=[
                    dict(combination=name, run_id=x.snapshot["run_id"], status="passed")
                    for x in b.inputs
                ],
            )
        )
    directory = run_compare(
        base_paths, candidate_paths, cwd=tmp_path, options=CompareOptions()
    )
    doc = read(directory / "compare.json")
    assert doc["comparison_policy"] is None and doc["policy_sha256"] is None
    assert {
        g["comparison_policy"]["quality_margin"] for g in doc["combinations"].values()
    } == {0.01, 0.05}
    for name, group in doc["combinations"].items():
        registry = _documents()["baseline"]
        key = group["baseline_key"]
        registry.update(
            key=key,
            workload=group["workload"],
            comparison_policy=group["comparison_policy"],
            policy_sha256=group["policy_sha256"],
        )
        ids = {a["run_id"] for a in group["attempts"]["baseline"]}
        registry["current"].update(
            snapshots=[
                read(directory / r["path"])
                for r in doc["inputs"]["baseline"]
                if r["run_id"] in ids
            ],
            attempts=group["attempts"]["baseline"],
            source_run_ids=sorted(ids),
        )
        registry["current"]["variant"] = registry["current"]["snapshots"][0][
            "fingerprint"
        ]["variant"]
        path = f"inputs/baseline_registry/{key}.json"
        put(directory, path, registry)
        doc["inputs"]["baseline_registry"][key] = dict(
            path=path,
            sha256=hashlib.sha256((directory / path).read_bytes()).hexdigest(),
        )
    put(directory, "compare.json", doc)
    assert (
        len({ref["sha256"] for ref in doc["inputs"]["baseline_registry"].values()}) == 2
    )
    assert recompute_comparison(directory) == doc


def test_confirmation_rejects_unverified_reset_preparation(tmp_path):
    from memory_bench_platform.flywheel.compare import run_compare

    original, template = discovery(tmp_path)
    group = fresh(tmp_path, template, original)
    group = replace(
        group,
        attempts=tuple(
            {**a, "preparation": {"state_verified": False, "state_digest": "a" * 64}}
            for a in group.attempts
        ),
    )
    candidate = manifest(tmp_path / "unverified", group)
    with pytest.raises(ValueError):
        run_compare(
            [], [candidate], cwd=tmp_path, options=CompareOptions(), confirm_of=original
        )


@pytest.mark.parametrize("side", ["baseline", "candidate"])
def test_missing_snapshot_symlink_never_writes_outside_run(tmp_path, side):
    from memory_bench_platform.flywheel.compare import run_compare

    baseline, candidate, _ = pair(tmp_path)
    run = native_run(tmp_path / "missing")
    outside = tmp_path / "outside" / "reports" / "metric_snapshot.json"
    (run / "reports/metric_snapshot.json").symlink_to(outside)
    with pytest.raises(ValueError):
        run_compare(
            [run if side == "baseline" else baseline],
            [run if side == "candidate" else candidate],
            cwd=tmp_path,
            options=CompareOptions(),
        )
    assert not outside.parent.parent.exists()
    assert (run / "reports/metric_snapshot.json").is_symlink()
    assert not (tmp_path / "runs/comparisons").exists()


@pytest.mark.parametrize("ended", ["2099-01-01T00:00:00Z", "2000-01-01T00:00:00Z"])
def test_confirmation_rejects_invalid_attempt_completion(tmp_path, ended):
    from memory_bench_platform.flywheel.compare import run_compare

    original, template = discovery(tmp_path)
    group = fresh(tmp_path, template, original)
    group = replace(
        group, attempts=tuple({**a, "ended_at": ended} for a in group.attempts)
    )
    candidate = manifest(tmp_path / "fresh", group)
    with pytest.raises(ValueError):
        run_compare(
            [], [candidate], cwd=tmp_path, options=CompareOptions(), confirm_of=original
        )


@pytest.mark.parametrize("field", ["started_at", "completed_at", "compare_id"])
def test_replay_binds_comparison_identity_and_times(tmp_path, field):
    from memory_bench_platform.flywheel.compare import recompute_comparison

    original, _ = discovery(tmp_path)
    document = read(original / "compare.json")
    document[field] = "changed-id" if field == "compare_id" else "2000-01-01T00:00:00Z"
    if field == "completed_at":
        document["started_at"] = "1999-01-01T00:00:00Z"
    put(original, "compare.json", document)
    with pytest.raises(ValueError):
        recompute_comparison(original)


@pytest.mark.parametrize("declared", [None, "f" * 64])
@pytest.mark.parametrize("side", ["discovery", "confirmation"])
def test_confirmation_requires_frozen_declared_candidate_policy(
    tmp_path, declared, side
):
    from memory_bench_platform.flywheel.compare import run_compare

    baseline, candidate, template = pair(tmp_path)
    if side == "discovery":
        candidate = manifest(
            tmp_path / "bad-policy",
            change(
                cohort(template, "c", latency=80),
                lambda s: s["execution"].update(declared_policy_sha256=declared),
            ),
        )
    original = run_compare(
        [baseline], [candidate], cwd=tmp_path, options=CompareOptions()
    )
    group = fresh(tmp_path, template, original)
    if side == "confirmation":
        group = change(
            group, lambda s: s["execution"].update(declared_policy_sha256=declared)
        )
    candidate = manifest(tmp_path / "fresh", group)
    with pytest.raises(ValueError):
        run_compare(
            [], [candidate], cwd=tmp_path, options=CompareOptions(), confirm_of=original
        )


def test_confirmation_requires_identifiable_candidate_configuration(tmp_path):
    from memory_bench_platform.flywheel.compare import run_compare

    baseline, _, template = pair(tmp_path)
    empty = dict(
        versions={}, image_ids={}, config_hashes={}, deployment_config_sha256=None
    )
    group = change(
        cohort(template, "c", latency=80),
        lambda s: s["fingerprint"].update(variant=empty),
    )
    original = run_compare(
        [baseline],
        [manifest(tmp_path / "empty", group)],
        cwd=tmp_path,
        options=CompareOptions(),
    )
    group = change(
        fresh(tmp_path, template, original),
        lambda s: s["fingerprint"].update(variant=empty),
    )
    with pytest.raises(ValueError):
        run_compare(
            [],
            [manifest(tmp_path / "fresh", group)],
            cwd=tmp_path,
            options=CompareOptions(),
            confirm_of=original,
        )


@pytest.mark.parametrize("secret", ["case", "group", "version"])
@pytest.mark.parametrize("boundary", ["writer", "replay"])
def test_comparison_rejects_unredacted_snapshot_metadata(tmp_path, secret, boundary):
    from memory_bench_platform.flywheel.compare import run_compare, recompute_comparison
    from memory_bench_platform.flywheel.schema import sha256_json

    def expose(s):
        if secret == "case":
            cases = s["quality"]["cases"]
            cases["PRIVATE_BUSINESS_QUESTION"] = cases.pop(next(iter(cases)))
        elif secret == "group":
            s["quality"]["groups"] = {
                "case-0": dict(sample="PRIVATE_BUSINESS_QUESTION", category="category")
            }
        else:
            s["fingerprint"]["variant"]["versions"]["agent"] = "sk-MY_PRIVATE_KEY"

    if boundary == "writer":
        baseline, _, template = pair(tmp_path)
        group = change(cohort(template, "c"), expose)
        candidate = manifest(tmp_path / "unsafe", group)
        with pytest.raises(ValueError, match="unsafe_snapshot_metadata"):
            run_compare([baseline], [candidate], cwd=tmp_path, options=CompareOptions())
        assert not (tmp_path / "runs/comparisons").exists()
    else:
        original, _ = discovery(tmp_path)
        document = read(original / "compare.json")
        ref = document["inputs"]["candidate"][0]
        snapshot = read(original / ref["path"])
        expose(snapshot)
        put(original, ref["path"], snapshot)
        ref["snapshot_sha256"] = sha256_json(snapshot)
        put(original, "compare.json", document)
        with pytest.raises(ValueError, match="unsafe_snapshot_metadata"):
            recompute_comparison(original)


@pytest.mark.parametrize("bad", ["path", "kind", "text", "role"])
def test_replay_rejects_non_native_candidate_evidence(tmp_path, bad):
    from memory_bench_platform.flywheel.compare import recompute_comparison
    from memory_bench_platform.flywheel.schema import sha256_json

    original, _ = discovery(tmp_path)
    document = read(original / "compare.json")
    evidence = dict(
        schema="findings/1",
        scope="run",
        role=None,
        source=dict(
            run_ids=[document["inputs"]["candidate"][0]["run_id"]], compare_id=None
        ),
        findings=[
            dict(
                id="a" * 16,
                kind="bottleneck_candidate",
                subject=dict(
                    combination="combo",
                    target="memory",
                    phase="recall",
                    stage="vector_search",
                    metric="p95_ms",
                ),
                observation=dict(
                    baseline=None, candidate=4, delta_rel=None, ci95=None, unit="ms"
                ),
                evidence=[
                    dict(
                        path="reports/profiling_analysis.json",
                        pointer="/bottleneck_candidates/0",
                    )
                ],
                confidence="supported",
                next_experiment="按相同固定协议复跑并核对阶段耗时与请求关联；候选仅表明相关性，再做单变量对照实验。",
                suggested_change=None,
            )
        ],
    )
    if bad == "kind":
        evidence["findings"][0]["kind"] = "improvement"
    if bad == "text":
        evidence["findings"][0]["next_experiment"] = "sk-PRIVATE_KEY"
    if bad == "role":
        evidence["role"] = "discovery"
    path = (
        "inputs/evidence/"
        + ("rogue" if bad == "path" else sha256_json(evidence))
        + ".json"
    )
    put(original, path, evidence)
    document["inputs"]["evidence"].append(
        dict(
            path=path, sha256=hashlib.sha256((original / path).read_bytes()).hexdigest()
        )
    )
    put(original, "compare.json", document)
    with pytest.raises(ValueError):
        recompute_comparison(original)


def test_package_patch_version_does_not_invalidate_frozen_methods(
    tmp_path, monkeypatch
):
    import memory_bench_platform.flywheel.compare as module

    original, _ = discovery(tmp_path)
    document = read(original / "compare.json")
    monkeypatch.setattr(module, "__version__", "0.1.1")
    assert module.recompute_comparison(original) == document


@pytest.mark.parametrize("include_required", [False, True])
def test_cli_reasserted_metrics_preserve_archived_thresholds_and_verdict(
    tmp_path, capsys, monkeypatch, include_required
):
    from memory_bench_platform.cli import main
    from memory_bench_platform.flywheel.compare import recompute_comparison

    template = build_snapshot(native_run(tmp_path / "template"))
    policy = options(
        quality_margin=0.05,
        alpha=0.1,
        min_coverage=0.9,
        min_effect=0.1,
        guardrail_margin=0.1,
    ).policy()
    a = manifest(tmp_path / "a", cohort(template, "b", policy=policy))
    b = manifest(
        tmp_path / "b", cohort(template, "c", score=0.87, latency=80, policy=policy)
    )
    monkeypatch.chdir(tmp_path)
    argv = ["compare", "--baseline", str(a), "--candidate", str(b)]
    main(argv)
    original = read(Path(capsys.readouterr().out.strip()) / "compare.json")
    assert original["total_verdict"] == "improved"
    extra = ["--primary-metric", "step:memory:recall.p95_ms"]
    if include_required:
        extra += ["--required-metric", "step:memory:recall.p95_ms"]
    main(argv + extra)
    directory = Path(capsys.readouterr().out.strip())
    repeated = read(directory / "compare.json")
    assert repeated["comparison_policy"] == policy
    assert repeated["policy_sha256"] == original["policy_sha256"]
    assert repeated["total_verdict"] == "improved"
    assert repeated["combinations"]["combo"]["policy_predeclared"] is True
    assert recompute_comparison(directory) == repeated


def test_cli_primary_metric_with_explicit_default_threshold_still_overrides(
    tmp_path, capsys, monkeypatch
):
    from memory_bench_platform.cli import main

    template = build_snapshot(native_run(tmp_path / "template"))
    policy = options(quality_margin=0.05, guardrail_margin=0.1).policy()
    a = manifest(tmp_path / "a", cohort(template, "b", policy=policy))
    b = manifest(
        tmp_path / "b", cohort(template, "c", score=0.87, latency=80, policy=policy)
    )
    monkeypatch.chdir(tmp_path)
    main(
        [
            "compare",
            "--baseline",
            str(a),
            "--candidate",
            str(b),
            "--primary-metric",
            "step:memory:recall.p95_ms",
            "--quality-margin",
            ".01",
        ]
    )
    document = read(Path(capsys.readouterr().out.strip()) / "compare.json")
    assert document["comparison_policy"]["quality_margin"] == 0.01
    assert document["comparison_policy"]["guardrail_margin"] == 0.1
    assert document["total_verdict"] == "quality_regression"
    assert document["combinations"]["combo"]["policy_predeclared"] is False


@pytest.mark.parametrize("boundary", ["writer", "replay"])
@pytest.mark.parametrize("ended", ["2099-01-01T00:00:00Z", "reversed", None, "valid"])
def test_confirmation_checks_supplied_completion_of_excluded_snapshot(
    tmp_path, boundary, ended
):
    from memory_bench_platform.flywheel.compare import run_compare, recompute_comparison
    from memory_bench_platform.flywheel.schema import sha256_json

    original, template = discovery(tmp_path)
    group = fresh(tmp_path, template, original, count=4)
    if ended == "reversed":
        ended = group.inputs[0].snapshot["execution"]["started_at"]
        started = group.inputs[0].snapshot["execution"]["ended_at"]
        completed = (
            (
                datetime.fromisoformat(started.replace("Z", "+00:00"))
                + timedelta(microseconds=1)
            )
            .isoformat()
            .replace("+00:00", "Z")
        )
        group = change(
            group,
            lambda s: s["execution"].update(started_at=started, ended_at=completed),
        )
        group = replace(
            group,
            attempts=tuple(
                {**a, "started_at": started, "ended_at": completed}
                for a in group.attempts
            ),
        )
        # The reversed end is still after discovery: a range-only check misses it.
    failed_id = group.inputs[-1].snapshot["run_id"]

    def fail(s):
        if s["run_id"] == failed_id:
            s["validity"].update(valid=False, excluded_reason="execution_failure")
            s["execution"]["failure_kind"] = "harness_failure"
            if boundary == "writer" and ended != "valid":
                s["execution"]["ended_at"] = ended

    group = change(group, fail)
    group = replace(
        group,
        attempts=tuple(
            (
                {**a, "status": "failed", "failure_kind": "harness_failure"}
                if a["run_id"] == failed_id
                else a
            )
            for a in group.attempts
        ),
    )
    candidate = manifest(
        tmp_path / "confirm",
        group,
        repeat=4,
        suite_rows=[
            dict(
                combination="combo",
                run_id=a["run_id"],
                status="failed" if a["run_id"] == failed_id else "passed",
            )
            for a in group.attempts
        ],
    )
    kwargs = dict(cwd=tmp_path, options=CompareOptions(), confirm_of=original)
    invalid = ended not in (None, "valid")
    if boundary == "writer" and invalid:
        with pytest.raises(ValueError, match="confirmation_run_not_completed"):
            run_compare([], [candidate], **kwargs)
        return
    confirmed = run_compare([], [candidate], **kwargs)
    document = read(confirmed / "compare.json")
    assert document["total_verdict"] == "improved"
    counts = document["combinations"]["combo"]["reliability_gate"]["candidate"]
    assert (
        counts["attempted"] == 4
        and counts["harness_failures"] == 1
        and counts["completed"] == 3
    )
    if boundary == "replay" and ended != "valid":
        (ref,) = [
            r for r in document["inputs"]["candidate"] if r["run_id"] == failed_id
        ]
        snapshot = read(confirmed / ref["path"])
        snapshot["execution"]["ended_at"] = ended
        put(confirmed, ref["path"], snapshot)
        ref["snapshot_sha256"] = sha256_json(snapshot)
        put(confirmed, "compare.json", document)
    if boundary == "replay" and invalid:
        with pytest.raises(ValueError, match="confirmation_run_not_completed"):
            recompute_comparison(confirmed)
    else:
        assert recompute_comparison(confirmed) == document


def test_explicit_revision_denial_survives_archive_replay(tmp_path):
    from memory_bench_platform.flywheel.compare import run_compare

    template = build_snapshot(native_run(tmp_path / "template"))
    policy = options(allow_unrevisioned_models=True).policy()
    a, b = [manifest(tmp_path / name, cohort(template, name, policy=policy))
            for name in ("baseline", "candidate")]
    for opt, expected in [(CompareOptions(allow_unrevisioned_models=False), False),
                          (CompareOptions(), True)]:
        directory = run_compare([a], [b], cwd=tmp_path, options=opt)
        row = read(directory / "compare.json")["combinations"]["combo"]
        assert row["comparison_policy"].get("allow_unrevisioned_models", False) is expected
