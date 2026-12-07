"""Team baselines require complete controls and fresh confirmed improvements."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
from importlib import import_module
import json
from pathlib import Path
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
import os

import pytest

from flywheel_fixtures import native_run, put
from test_flywheel_compare import cohort, change, manifest, options
from test_flywheel_cli import fresh, read
from memory_bench_platform.flywheel.compare import (
    CompareOptions,
    run_compare,
    recompute_comparison,
)
from memory_bench_platform.flywheel.schema import sha256_json, validate_document
from memory_bench_platform.flywheel.snapshot import build_snapshot


def api():
    try:
        return import_module("memory_bench_platform.flywheel.baseline")
    except ModuleNotFoundError:
        pytest.fail("Task8 baseline registry is not implemented")


@pytest.fixture
def template(tmp_path):
    return build_snapshot(native_run(tmp_path / "template"))


def experiment(root, template, prefix, *, latency=100, policy=None, count=3, edit=None):
    group = cohort(template, prefix, latency=latency, policy=policy, count=count)
    if edit:
        group = change(group, edit)
    return manifest(root, group, repeat=count)


def force(root, template, directory, *, prefix="seed", policy=None, latency=100):
    source = experiment(root / prefix, template, prefix, latency=latency, policy=policy)
    (path,) = api().force_promote(
        [source], cwd=root, directory=directory, reason="reference configuration"
    )
    return path


def chain(root, template, *, directory=None):
    if directory is None:
        baseline = [experiment(root / "base", template, "base")]
        against = False
    else:
        force(root, template, directory)
        baseline, against = [], True
    candidate = experiment(root / "candidate", template, "candidate", latency=80)
    discovery = run_compare(
        baseline,
        [candidate],
        cwd=root,
        options=CompareOptions(),
        against_baseline=against,
        baseline_dir=directory,
    )
    candidate = manifest(root / "confirm", fresh(root, template, discovery))
    confirmation = run_compare(
        [],
        [candidate],
        cwd=root,
        options=CompareOptions(),
        against_baseline=against,
        confirm_of=discovery,
    )
    return discovery, confirmation


def test_registry_directory_precedence_and_relative_paths(tmp_path, monkeypatch):
    module = api()
    monkeypatch.delenv("MEMORY_BENCH_BASELINE_DIR", raising=False)
    assert module.resolve_baseline_dir(tmp_path) == tmp_path / "baselines"
    monkeypatch.setenv("MEMORY_BENCH_BASELINE_DIR", "team-registry")
    assert module.resolve_baseline_dir(tmp_path) == tmp_path / "team-registry"
    assert (
        module.resolve_baseline_dir(tmp_path, Path("explicit")) == tmp_path / "explicit"
    )
    assert not (tmp_path / "baselines").exists()


def test_force_initialization_reset_history_and_old_comparison_replay(
    tmp_path, template
):
    module = api()
    directory = tmp_path / "baselines"
    path = force(tmp_path, template, directory)
    original = module.load_baseline(directory, path.stem)
    validate_document(original, "baseline.schema.json")
    assert original["current"]["promotion_kind"] == "initialization"
    assert (
        original["current"]["forced"] is True and original["current"]["compare"] is None
    )
    assert (
        len(original["current"]["snapshots"])
        == len(original["current"]["attempts"])
        == 3
    )
    assert module.list_baselines(directory) == [original]
    assert module.load_baseline(directory, "locomo-" + "f" * 16) is None
    candidate = experiment(tmp_path / "candidate", template, "candidate", latency=80)
    compared = run_compare(
        [],
        [candidate],
        cwd=tmp_path,
        options=CompareOptions(),
        against_baseline=True,
        baseline_dir=directory,
    )
    saved = read(compared / "compare.json")
    new_policy = options(quality_margin=0.05).policy()
    force(tmp_path, template, directory, prefix="reset", policy=new_policy)
    updated = module.load_baseline(directory, path.stem)
    assert (
        updated["current"]["promotion_kind"] == "reset" and updated["current"]["forced"]
    )
    assert updated["comparison_policy"] == new_policy
    (previous,) = updated["history"]
    assert previous["comparison_policy"] == original["comparison_policy"]
    assert previous["policy_sha256"] == original["policy_sha256"]
    for snapshot in previous["snapshots"]:
        assert all(
            "samples_ms" not in m for m in snapshot["performance"]["metrics"].values()
        )
    shutil.rmtree(directory)
    assert recompute_comparison(compared) == saved


@pytest.mark.parametrize(
    "bad",
    [
        "single",
        "context",
        "profile",
        "facts",
        "carry",
        "mock",
        "quality",
        "unverified",
        "system",
        "unknown",
        "required",
        "latency",
        "success",
        "variant",
        "policy",
        "preparation",
    ],
)
def test_force_cannot_bypass_promotion_hard_requirements(tmp_path, template, bad):
    module = api()
    group = cohort(template, "candidate", count=1 if bad == "single" else 3)

    def invalid(s):
        if bad == "context":
            s["created_from"]["files"].pop("records/deployment_context.json", None)
        elif bad == "profile":
            s["hardware"]["profile"] = None
            s["fingerprint"]["workload"]["hardware_profile"] = None
        elif bad == "facts":
            s["hardware"]["facts"]["arch"] = None
        elif bad == "carry":
            s["protocol"]["state"]["policy"] = "carry_over"
        elif bad == "mock":
            s["fingerprint"]["workload"]["model_mode"] = "mock-fixed"
        elif bad == "quality":
            s["quality"]["evaluation_coverage"] = 0.99
        elif bad == "unverified":
            s["protocol"]["controls_status"] = "unverified"
        elif bad in ("system", "unknown"):
            s["execution"]["failure_kind"] = bad + "_failure"
            s["validity"].update(valid=False, excluded_reason="execution_failure")
        elif bad == "required":
            s["performance"]["metrics"].clear()
        elif bad == "latency":
            s["performance"]["metrics"]["step:memory:recall"]["samples_ms"] = []
        elif bad == "success":
            s["performance"]["metrics"]["step:memory:recall"]["success_rate"] = 0.9
        elif bad == "variant" and s["run_id"].endswith("-0"):
            s["fingerprint"]["variant"]["image_ids"]["memory"] = "sha256:" + "f" * 64
        elif bad == "policy":
            s["execution"]["declared_policy_sha256"] = None

        s["fingerprint"]["workload"]["protocol_sha256"] = sha256_json(s["protocol"])

    group = change(group, invalid)
    if bad == "preparation":
        group = replace(
            group,
            attempts=tuple(
                {**a, "preparation": dict(state_verified=False, state_digest=None)}
                for a in group.attempts
            ),
        )
    source = manifest(
        tmp_path / "input", group, repeat=group.planned_count, suite_rows=[]
    )
    directory = tmp_path / "baselines"
    with pytest.raises(ValueError):
        module.force_promote(
            [source], cwd=tmp_path, directory=directory, reason="initialization"
        )
    assert not list(directory.glob("*.json"))


@pytest.mark.parametrize("reason", ["", "   "])
def test_force_requires_nonempty_reason(tmp_path, template, reason):
    source = experiment(tmp_path / "input", template, "seed")
    with pytest.raises(ValueError):
        api().force_promote(
            [source], cwd=tmp_path, directory=tmp_path / "baselines", reason=reason
        )


def test_force_accepts_variable_complete_quality_without_claiming_improvement(
    tmp_path, template
):
    group = change(
        cohort(template, "vary"),
        lambda s: s["quality"].update(
            cases={
                k: int(i < (50 if s["run_id"].endswith("-0") else 100))
                for i, k in enumerate(s["quality"]["cases"])
            },
            primary_score=0.5 if s["run_id"].endswith("-0") else 1.0,
        ),
    )
    source = manifest(tmp_path / "input", group)
    (path,) = api().force_promote(
        [source], cwd=tmp_path, directory=tmp_path / "baselines", reason="reference"
    )
    assert read(path)["current"]["promotion_kind"] == "initialization"


@pytest.mark.parametrize("existing", [False, True])
def test_confirmed_promotion_preserves_only_confirmation_candidates(
    tmp_path, template, existing
):
    module = api()
    directory = tmp_path / "baselines"
    discovery, confirmation = chain(
        tmp_path, template, directory=directory if existing else None
    )
    with pytest.raises(ValueError):
        module.promote_compare(
            discovery,
            directory=directory,
            combination=None,
            reason="discovery is not enough",
        )
    path = module.promote_compare(
        confirmation,
        directory=directory,
        combination=None,
        reason="confirmed optimization",
    )
    saved = read(confirmation / "compare.json")
    record = module.load_baseline(directory, path.stem)
    assert record["current"]["promotion_kind"] == "confirmed_improvement"
    assert record["current"]["forced"] is False
    assert record["current"]["compare"] == dict(
        compare_id=saved["compare_id"],
        discovery_compare_id=read(discovery / "compare.json")["compare_id"],
        verdict="improved",
        strength="replicated",
    )
    assert set(record["current"]["source_run_ids"]) == {"fresh-0", "fresh-1", "fresh-2"}
    assert {s["run_id"] for s in record["current"]["snapshots"]} == {
        "fresh-0",
        "fresh-1",
        "fresh-2",
    }
    assert len(record["history"]) == int(existing)
    assert recompute_comparison(confirmation) == saved
    with pytest.raises(ValueError):
        module.promote_compare(
            confirmation, directory=directory, combination=None, reason="stale repeat"
        )


def test_against_baseline_freezes_registry_and_survives_copied_directory(
    tmp_path, template
):
    directory = tmp_path / "original"
    path = force(tmp_path, template, directory)
    copied = tmp_path / "copied"
    shutil.copytree(directory, copied)
    shutil.rmtree(directory)
    shutil.rmtree(tmp_path / "seed")
    candidate = experiment(tmp_path / "candidate", template, "candidate", latency=80)
    compared = run_compare(
        [],
        [candidate],
        cwd=tmp_path,
        options=CompareOptions(),
        against_baseline=True,
        baseline_dir=copied,
    )
    document = read(compared / "compare.json")
    row = document["combinations"]["combo"]
    assert row["lookup_status"] == "found" and row["verdict"] == "improved"
    ref = document["inputs"]["baseline_registry"][path.stem]
    assert (compared / ref["path"]).read_bytes() == (copied / path.name).read_bytes()
    assert (
        ref["sha256"] == hashlib.sha256((copied / path.name).read_bytes()).hexdigest()
    )
    shutil.rmtree(copied)
    assert recompute_comparison(compared) == document


def test_against_baseline_missing_profile_is_error_and_missing_key_is_inconclusive(
    tmp_path, template
):
    api()
    candidate = experiment(tmp_path / "candidate", template, "candidate", latency=80)
    compared = run_compare(
        [],
        [candidate],
        cwd=tmp_path,
        options=CompareOptions(),
        against_baseline=True,
        baseline_dir=tmp_path / "missing-registry",
    )
    document = read(compared / "compare.json")
    assert document["total_verdict"] == "inconclusive"
    assert document["combinations"]["combo"]["lookup_status"] == "no_baseline"
    assert recompute_comparison(compared) == document
    candidate = experiment(
        tmp_path / "unknown",
        template,
        "unknown",
        edit=lambda s: (
            s["hardware"].update(profile=None),
            s["fingerprint"]["workload"].update(hardware_profile=None),
        ),
    )
    with pytest.raises(ValueError):
        run_compare(
            [],
            [candidate],
            cwd=tmp_path,
            options=CompareOptions(),
            against_baseline=True,
            baseline_dir=tmp_path / "missing-registry",
        )


@pytest.mark.parametrize("mutation", ["registry", "snapshot", "verdict", "policy"])
def test_promotion_rejects_stale_or_tampered_evidence(tmp_path, template, mutation):
    directory = tmp_path / "baselines"
    discovery, confirmation = chain(tmp_path, template, directory=directory)
    document = read(confirmation / "compare.json")
    if mutation == "registry":
        force(tmp_path, template, directory, prefix="other")
    elif mutation == "snapshot":
        ref = document["inputs"]["candidate"][0]
        value = read(confirmation / ref["path"])
        value["performance"]["metrics"]["step:memory:recall"]["samples_ms"] = [1]
        put(confirmation, ref["path"], value)
    else:
        if mutation == "verdict":
            document["combinations"]["combo"]["verdict"] = "regressed"
        else:
            document["combinations"]["combo"]["comparison_policy"][
                "quality_margin"
            ] = 0.5
        put(confirmation, "compare.json", document)
    with pytest.raises(ValueError):
        api().promote_compare(
            confirmation, directory=directory, combination=None, reason="must reject"
        )


def test_existing_key_requires_registry_bound_discovery(tmp_path, template):
    discovery, confirmation = chain(tmp_path, template)
    directory = tmp_path / "baselines"
    force(tmp_path, template, directory)
    with pytest.raises(ValueError):
        api().promote_compare(
            confirmation,
            directory=directory,
            combination=None,
            reason="unbound comparison",
        )


def test_registry_rejects_missing_history_policy_and_invalid_confirmed_verdict(
    tmp_path, template
):
    module = api()
    directory = tmp_path / "baselines"
    path = force(tmp_path, template, directory)
    force(tmp_path, template, directory, prefix="reset")
    original = read(path)
    for field in ["comparison_policy", "policy_sha256"]:
        modified = deepcopy(original)
        modified["history"][0].pop(field)
        put(directory, path.name, modified)
        with pytest.raises(ValueError):
            module.load_baseline(directory, path.stem)
    put(directory, path.name, original)
    discovery, confirmation = chain(tmp_path / "second", template)
    promoted = module.promote_compare(
        confirmation,
        directory=tmp_path / "second-registry",
        combination=None,
        reason="confirmed",
    )
    confirmed = read(promoted)
    for verdict in [
        "quality_regression",
        "regressed",
        "mixed",
        "inconclusive",
        "incomparable",
        "invalid",
    ]:
        modified = deepcopy(confirmed)
        modified["current"]["compare"]["verdict"] = verdict
        put(promoted.parent, promoted.name, modified)
        with pytest.raises(ValueError):
            module.load_baseline(promoted.parent, promoted.stem)


@pytest.mark.parametrize("existing", [False, True])
def test_two_processes_cannot_promote_same_stale_confirmation(
    tmp_path, template, existing
):
    directory = tmp_path / "baselines"
    _, confirmation = chain(
        tmp_path, template, directory=directory if existing else None
    )
    command = [
        sys.executable,
        "-m",
        "memory_bench_platform.cli",
        "baseline",
        "promote",
        "--compare",
        str(confirmation),
        "--baseline-dir",
        str(directory),
        "--reason",
        "concurrent confirmation",
    ]
    env = {
        **os.environ,
        "PYTHONPATH": str(
            Path(import_module("memory_bench_platform").__file__).parent.parent
        ),
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(
                lambda _: subprocess.run(
                    command, cwd=tmp_path, env=env, capture_output=True, text=True
                ),
                range(2),
            )
        )
    assert sorted(r.returncode for r in outcomes) == [0, 2], [
        (r.returncode, r.stderr) for r in outcomes
    ]
    (path,) = directory.glob("*.json")
    record = api().load_baseline(directory, path.stem)
    assert len(record["history"]) == int(existing)
    assert not list(directory.glob(".baseline-*"))


@pytest.mark.parametrize(
    "target", ["../escape", "locomo-" + "a" * 16 + "/", "/tmp/escape"]
)
def test_registry_keys_cannot_escape_root(tmp_path, target):
    with pytest.raises(ValueError):
        api().load_baseline(tmp_path, target)


def named_source(root, template, prefix, name, *, digest="a", policy=None, group=None):
    group = group or cohort(template, prefix, latency=80, policy=policy)
    group = change(
        group,
        lambda s: s["fingerprint"]["variant"]["image_ids"].update(
            memory="sha256:" + digest * 64
        ),
    )
    group = replace(
        group, attempts=tuple({**a, "combination": name} for a in group.attempts)
    )
    return manifest(
        root,
        group,
        suite_rows=[
            dict(combination=name, run_id=a["run_id"], status="passed")
            for a in group.attempts
        ],
    )


@pytest.mark.parametrize("excluded", [False, True])
def test_shared_key_combinations_compare_confirm_and_promote_explicit_selection(
    tmp_path, template, excluded
):
    module = api()
    directory = tmp_path / "baselines"
    if excluded:
        group = cohort(template, "seed")
        extra = change(
            cohort(template, "a-excluded", count=1),
            lambda s: (
                s["execution"].update(failure_kind="harness_failure"),
                s["validity"].update(valid=False, excluded_reason="execution_failure"),
                s["fingerprint"]["workload"].update(benchmark_id="foreign"),
            ),
        )
        group = replace(
            group,
            inputs=group.inputs + extra.inputs,
            attempts=group.attempts
            + tuple(
                {**a, "round": 4, "status": "failed", "failure_kind": "harness_failure"}
                for a in extra.attempts
            ),
            planned_count=4,
        )
        source = manifest(tmp_path / "seed", group, repeat=4, suite_rows=[])
        (path,) = module.force_promote(
            [source],
            cwd=tmp_path,
            directory=directory,
            reason="retain excluded evidence",
        )
    else:
        path = force(tmp_path, template, directory)
    candidates = [
        named_source(tmp_path / name, template, name, name, digest=digest)
        for name, digest in [("alpha", "b"), ("beta", "c")]
    ]
    discovery = run_compare(
        [],
        candidates,
        cwd=tmp_path,
        options=CompareOptions(),
        against_baseline=True,
        baseline_dir=directory,
    )
    document = read(discovery / "compare.json")
    assert document["total_verdict"] == "improved"
    assert len(document["inputs"]["baseline_registry"]) == 1 and len(
        document["inputs"]["baseline"]
    ) == (4 if excluded else 3)
    assert {r["baseline_key"] for r in document["combinations"].values()} == {path.stem}
    candidates = [
        named_source(
            tmp_path / (name + "-fresh"),
            template,
            name + "-fresh",
            name,
            digest=digest,
            group=fresh(tmp_path, template, discovery, prefix=name + "-fresh"),
        )
        for name, digest in [("alpha", "b"), ("beta", "c")]
    ]
    confirmed = run_compare(
        [],
        candidates,
        cwd=tmp_path,
        options=CompareOptions(),
        against_baseline=True,
        confirm_of=discovery,
    )
    with pytest.raises(ValueError, match="promotion_combination_required"):
        module.promote_compare(
            confirmed, directory=directory, combination=None, reason="ambiguous choice"
        )
    module.promote_compare(
        confirmed, directory=directory, combination="beta", reason="select beta"
    )
    assert set(read(path)["current"]["source_run_ids"]) == {
        "beta-fresh-0",
        "beta-fresh-1",
        "beta-fresh-2",
    }
    assert recompute_comparison(confirmed) == read(confirmed / "compare.json")


@pytest.mark.parametrize("conflict", ["variant", "policy"])
def test_force_rejects_same_key_ambiguous_groups_before_any_write(
    tmp_path, template, conflict
):
    a = named_source(tmp_path / "a", template, "a", "alpha")
    b = named_source(
        tmp_path / "b",
        template,
        "b",
        "beta",
        digest="b" if conflict == "variant" else "a",
        policy=options(quality_margin=0.05).policy() if conflict == "policy" else None,
    )
    directory = tmp_path / "baselines"
    with pytest.raises(ValueError, match="ambiguous_baseline_key"):
        api().force_promote(
            [a, b], cwd=tmp_path, directory=directory, reason="must not overwrite"
        )
    assert not list(directory.glob("*.json"))


@pytest.mark.parametrize(
    "failure,want",
    [("harness_failure", True), ("system_failure", False), ("unknown_failure", False)],
)
def test_promotion_retains_full_failure_denominator(tmp_path, template, failure, want):
    group = cohort(template, "seed", count=4)

    def failed(s):
        if s["run_id"] == "seed-3":
            s["execution"]["failure_kind"] = failure
            s["validity"].update(valid=False, excluded_reason="execution_failure")

    group = change(group, failed)
    group = replace(
        group,
        attempts=tuple(
            (
                {**a, "status": "failed", "failure_kind": failure}
                if a["run_id"] == "seed-3"
                else a
            )
            for a in group.attempts
        ),
    )
    source = manifest(tmp_path / "input", group, repeat=4, suite_rows=[])
    if not want:
        with pytest.raises(ValueError):
            api().force_promote(
                [source],
                cwd=tmp_path,
                directory=tmp_path / "baselines",
                reason="failure",
            )
    else:
        (path,) = api().force_promote(
            [source],
            cwd=tmp_path,
            directory=tmp_path / "baselines",
            reason="keep harness failure",
        )
        record = read(path)
        assert len(record["current"]["attempts"]) == 4
        candidate = experiment(
            tmp_path / "candidate", template, "candidate", latency=80
        )
        compared = run_compare(
            [],
            [candidate],
            cwd=tmp_path,
            options=CompareOptions(),
            against_baseline=True,
            baseline_dir=path.parent,
        )
        counts = read(compared / "compare.json")["combinations"]["combo"][
            "reliability_gate"
        ]["baseline"]
        assert counts == dict(
            planned=4,
            attempted=4,
            completed=3,
            harness_failures=1,
            system_failures=0,
            unknown_failures=0,
        )


@pytest.mark.parametrize(
    "git_name,want",
    [
        (None, "unknown"),
        ("Jane Doe", "Jane Doe"),
        ("private@example.invalid", "unknown"),
    ],
)
def test_promoted_by_uses_git_name_without_email(
    tmp_path, template, monkeypatch, git_name, want
):
    source = experiment(tmp_path / "input", template, "seed")
    config = tmp_path / "gitconfig"
    config.write_text(
        ""
        if git_name is None
        else "[user]\n name = " + git_name + "\n email = secret@example.invalid\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    (path,) = api().force_promote(
        [source], cwd=tmp_path, directory=tmp_path / "baselines", reason="reference"
    )
    record = read(path)
    assert record["current"]["promoted_by"] == want
    assert "secret@example.invalid" not in path.read_text()


def test_cli_baseline_repeated_run_show_and_list(
    tmp_path, template, monkeypatch, capsys
):
    from memory_bench_platform.cli import main

    directories = []
    for item in cohort(template, "seed").inputs:
        root = tmp_path / item.snapshot["run_id"]
        directories.append(root)
        put(root, "reports/metric_snapshot.json", item.snapshot)
        put(root, "records/declared_policy.json", options().policy())
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MEMORY_BENCH_BASELINE_DIR", raising=False)
    argv = ["baseline", "promote", "--force", "--reason", "reference"]
    for root in [*directories, directories[0]]:
        argv += ["--run", str(root)]
    main(argv)
    path = Path(capsys.readouterr().out.strip())
    assert len(read(path)["current"]["snapshots"]) == 3
    main(["baseline", "show", "--key", path.stem])
    assert json.loads(capsys.readouterr().out)["key"] == path.stem
    main(["baseline", "show", "--run", str(directories[0])])
    assert json.loads(capsys.readouterr().out)["key"] == path.stem
    main(["baseline", "list"])
    assert len(json.loads(capsys.readouterr().out)) == 1


def test_registry_and_lock_symlinks_do_not_escape_or_overwrite(tmp_path, template):
    directory = tmp_path / "baselines"
    path = force(tmp_path, template, directory)
    outside = tmp_path / "outside.json"
    outside.write_bytes(path.read_bytes())
    before = outside.read_bytes()
    path.unlink()
    path.symlink_to(outside)
    with pytest.raises(ValueError):
        api().load_baseline(directory, path.stem)
    path.unlink()
    lock = directory / ("." + path.stem + ".lock")
    lock.unlink()
    lock.symlink_to(outside)
    source = experiment(tmp_path / "other", template, "other")
    with pytest.raises(ValueError):
        api().force_promote(
            [source], cwd=tmp_path, directory=directory, reason="must reject"
        )
    assert outside.read_bytes() == before


def test_atomic_registry_replace_failure_preserves_previous_and_cleans_temporary(
    tmp_path, template, monkeypatch
):
    module = api()
    directory = tmp_path / "baselines"
    path = force(tmp_path, template, directory)
    before = path.read_bytes()
    source = experiment(tmp_path / "reset", template, "reset")

    def fail_replace(*args):
        raise OSError("simulated replacement failure")

    monkeypatch.setattr(module.os, "replace", fail_replace)
    with pytest.raises(OSError):
        module.force_promote(
            [source], cwd=tmp_path, directory=directory, reason="reset"
        )
    assert path.read_bytes() == before and not list(directory.glob(".baseline-*"))


@pytest.mark.parametrize("bad_end", ["2099-01-01T00:00:00Z", "2000-01-01T00:00:00Z"])
def test_force_rejects_invalid_time_evidence_in_excluded_failure(
    tmp_path, template, bad_end
):
    group = cohort(template, "seed", count=4)

    def failed(s):
        if s["run_id"] == "seed-3":
            s["execution"].update(failure_kind="harness_failure", ended_at=bad_end)
            s["validity"].update(valid=False, excluded_reason="execution_failure")

    group = change(group, failed)
    group = replace(
        group,
        attempts=tuple(
            (
                {**a, "status": "failed", "failure_kind": "harness_failure"}
                if a["run_id"] == "seed-3"
                else a
            )
            for a in group.attempts
        ),
    )
    source = manifest(tmp_path / "input", group, repeat=4, suite_rows=[])
    with pytest.raises(ValueError, match="baseline_run_not_completed"):
        api().force_promote(
            [source],
            cwd=tmp_path,
            directory=tmp_path / "baselines",
            reason="cannot bypass chronology",
        )
    assert not list((tmp_path / "baselines").glob("*.json"))


@pytest.mark.parametrize("stage", ["discovery", "confirmation"])
def test_both_discovery_and_confirmation_must_pass_before_promotion(
    tmp_path, template, stage
):
    baseline = experiment(tmp_path / "baseline", template, "baseline")
    candidate = manifest(
        tmp_path / "candidate",
        cohort(
            template,
            "candidate",
            latency=80,
            score=0.86 if stage == "discovery" else 0.9,
        ),
    )
    discovery = run_compare(
        [baseline], [candidate], cwd=tmp_path, options=CompareOptions()
    )
    group = fresh(tmp_path, template, discovery)
    if stage == "confirmation":
        group = change(
            group,
            lambda s: s["quality"].update(
                primary_score=0.86,
                cases={k: int(i < 86) for i, k in enumerate(s["quality"]["cases"])},
            ),
        )
    candidate = manifest(tmp_path / "confirm", group)
    confirmed = run_compare(
        [], [candidate], cwd=tmp_path, options=CompareOptions(), confirm_of=discovery
    )
    assert (
        read((discovery if stage == "discovery" else confirmed) / "compare.json")[
            "total_verdict"
        ]
        == "quality_regression"
    )
    with pytest.raises(ValueError, match="promotion_gates_not_passed"):
        api().promote_compare(
            confirmed,
            directory=tmp_path / "baselines",
            combination=None,
            reason="one stage failed",
        )


@pytest.mark.parametrize("location", ["current", "history"])
@pytest.mark.parametrize(
    "field,value", [("verdict", "quality_regression"), ("strength", "moderate")]
)
def test_loaded_confirmed_records_require_improved_and_replicated(
    tmp_path, template, location, field, value
):
    module = api()
    _, confirmed = chain(tmp_path, template)
    directory = tmp_path / "baselines"
    path = module.promote_compare(
        confirmed, directory=directory, combination=None, reason="confirmed"
    )
    if location == "history":
        force(
            tmp_path,
            template,
            directory,
            prefix="reset",
            policy=options(quality_margin=0.05).policy(),
        )
    record = read(path)
    entry = record["current"] if location == "current" else record["history"][0]
    entry["compare"][field] = value
    put(directory, path.name, record)
    with pytest.raises(ValueError):
        module.load_baseline(directory, path.stem)


@pytest.mark.parametrize("state", ["passed", "failed", "missing"])
def test_force_performance_only_requires_real_declared_correctness_evidence(
    tmp_path, template, state
):
    def performance_only(s):
        s["protocol"]["quality"].update(
            capability="performance_only",
            primary_metric=None,
            aggregation=None,
            judge=None,
            correctness_checks=[
                dict(id="check", metric="nonempty", operator="eq", threshold=True)
            ],
        )
        s["fingerprint"]["workload"]["protocol_sha256"] = sha256_json(s["protocol"])
        s["quality"].update(
            capability="performance_only",
            score_kind=None,
            primary_metric=None,
            primary_score=None,
            aggregation=None,
            case_total=None,
            case_graded=None,
            evaluation_coverage=None,
            expected_case_set_sha256=None,
            cases={},
            groups={},
            correctness_checks=[
                dict(
                    id="check",
                    state="unavailable" if state == "missing" else state,
                    observed=None if state == "missing" else state == "passed",
                    reason="check_not_executed" if state == "missing" else None,
                )
            ],
        )

    source = experiment(tmp_path / "input", template, "seed", edit=performance_only)
    if state != "passed":
        with pytest.raises(ValueError, match="baseline_quality_incomplete"):
            api().force_promote(
                [source],
                cwd=tmp_path,
                directory=tmp_path / "baselines",
                reason="requires correctness",
            )
    else:
        (path,) = api().force_promote(
            [source],
            cwd=tmp_path,
            directory=tmp_path / "baselines",
            reason="checked performance-only",
        )
        assert read(path)["current"]["promotion_kind"] == "initialization"


def contradict_controls(snapshot, violation):
    protocol = snapshot["protocol"]
    if violation in ("execution_missing", "execution_mismatch", "combined"):
        protocol["execution"]["qa_concurrency"] = (
            None if violation == "execution_missing" else 10
        )
    if violation in ("models_missing", "combined"):
        protocol["models"] = {}
    if violation in ("profiling", "combined"):
        protocol["measurement"]["source_policy"] = "profiling"
    if violation == "step_policy":
        protocol["measurement"]["source_policy"] = "step_timing"
        snapshot["performance"]["source"] = "profiling"
    snapshot["fingerprint"]["workload"]["protocol_sha256"] = sha256_json(protocol)


@pytest.mark.parametrize(
    "violation",
    [
        "execution_missing",
        "execution_mismatch",
        "models_missing",
        "profiling",
        "step_policy",
    ],
)
def test_force_rejects_contradictory_declared_controls(tmp_path, template, violation):
    source = experiment(
        tmp_path / "input",
        template,
        "seed",
        edit=lambda s: contradict_controls(s, violation),
    )
    with pytest.raises(ValueError, match="baseline_controls_unverified"):
        api().force_promote(
            [source],
            cwd=tmp_path,
            directory=tmp_path / "baselines",
            reason="cannot trust contradicted controls",
        )


def test_confirmed_promotion_rejects_contradicted_controls_even_when_both_reports_improve(
    tmp_path, template
):
    edit = lambda s: contradict_controls(s, "combined")
    baseline = experiment(tmp_path / "baseline", template, "baseline", edit=edit)
    candidate = experiment(
        tmp_path / "candidate", template, "candidate", latency=80, edit=edit
    )
    discovery = run_compare(
        [baseline], [candidate], cwd=tmp_path, options=CompareOptions()
    )
    candidate = manifest(
        tmp_path / "confirm", change(fresh(tmp_path, template, discovery), edit)
    )
    confirmed = run_compare(
        [], [candidate], cwd=tmp_path, options=CompareOptions(), confirm_of=discovery
    )
    assert (
        read(discovery / "compare.json")["total_verdict"]
        == read(confirmed / "compare.json")["total_verdict"]
        == "improved"
    )
    with pytest.raises(ValueError, match="baseline_controls_unverified"):
        api().promote_compare(
            confirmed,
            directory=tmp_path / "baselines",
            combination=None,
            reason="promotion requires actual controls",
        )


def test_promotion_checks_each_stage_against_its_frozen_completion_time(
    tmp_path, template, monkeypatch
):
    from memory_bench_platform.flywheel import archive

    clock = datetime(2050, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(archive, "_now", lambda: clock)
    baseline = experiment(tmp_path / "baseline", template, "baseline")
    started = (clock - timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
    ended = (clock + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    group = change(
        cohort(template, "candidate", latency=80),
        lambda s: s["execution"].update(started_at=started, ended_at=ended),
    )
    group = replace(
        group,
        attempts=tuple(
            {**a, "started_at": started, "ended_at": ended} for a in group.attempts
        ),
    )
    candidate = manifest(tmp_path / "candidate", group)
    discovery = run_compare(
        [baseline], [candidate], cwd=tmp_path, options=CompareOptions()
    )
    clock += timedelta(seconds=1)
    candidate = manifest(tmp_path / "confirm", fresh(tmp_path, template, discovery))
    confirmed = run_compare(
        [], [candidate], cwd=tmp_path, options=CompareOptions(), confirm_of=discovery
    )
    clock += timedelta(hours=2)
    with pytest.raises(ValueError, match="baseline_run_not_completed"):
        api().promote_compare(
            confirmed,
            directory=tmp_path / "baselines",
            combination=None,
            reason="a later promotion cannot repair earlier chronology",
        )


def test_history_uses_attempt_manifest_for_exclusion_identity(tmp_path, template):
    group = cohort(template, "seed", count=4)
    group = change(
        group,
        lambda s: (
            s["fingerprint"]["workload"].update(benchmark_id="foreign")
            if s["run_id"] == "seed-3"
            else None
        ),
    )
    group = replace(
        group,
        attempts=tuple(
            (
                {**a, "status": "failed", "failure_kind": "harness_failure"}
                if a["run_id"] == "seed-3"
                else a
            )
            for a in group.attempts
        ),
    )
    source = manifest(tmp_path / "seed", group, repeat=4, suite_rows=[])
    directory = tmp_path / "baselines"
    (path,) = api().force_promote(
        [source],
        cwd=tmp_path,
        directory=directory,
        reason="retain manifest-only exclusion",
    )
    force(tmp_path, template, directory, prefix="reset")
    record = api().load_baseline(directory, path.stem)
    assert len(record["history"][0]["snapshots"]) == 4
    (attempt,) = [
        a for a in record["history"][0]["attempts"] if a["run_id"] == "seed-3"
    ]
    assert attempt["failure_kind"] == "harness_failure"


@pytest.mark.parametrize("reverse", [False, True])
def test_force_same_key_merge_preserves_original_combination_and_round(
    tmp_path, template, reverse
):
    sources = [
        named_source(tmp_path / name, template, name, name)
        for name in ["alpha", "beta"]
    ]
    if reverse:
        sources.reverse()
    directory = tmp_path / "baselines"
    (path,) = api().force_promote(
        sources,
        cwd=tmp_path,
        directory=directory,
        reason="same physical cohort identity",
    )
    record = api().load_baseline(directory, path.stem)
    assert {(a["combination"], a["round"]) for a in record["current"]["attempts"]} == {
        (name, round_) for name in ["alpha", "beta"] for round_ in [1, 2, 3]
    }
    assert all(
        a["run_id"].startswith(a["combination"] + "-")
        for a in record["current"]["attempts"]
    )
    candidate = experiment(tmp_path / "candidate", template, "candidate", latency=60)
    compared = run_compare(
        [],
        [candidate],
        cwd=tmp_path,
        options=CompareOptions(),
        against_baseline=True,
        baseline_dir=directory,
    )
    counts = read(compared / "compare.json")["combinations"]["combo"][
        "reliability_gate"
    ]["baseline"]
    assert counts["planned"] == counts["attempted"] == counts["completed"] == 6


def test_registry_api_and_cli_reads_without_fcntl(tmp_path, template):
    directory = tmp_path / "baselines"
    path = force(tmp_path, template, directory)
    before = path.read_bytes()
    result = subprocess.run(
        [sys.executable, "-c", """
import contextlib, io, json, sys
from pathlib import Path
sys.modules['fcntl'] = None
from memory_bench_platform.flywheel.baseline import load_baseline, list_baselines
from memory_bench_platform.cli import main
path = Path(sys.argv[1])
expected = json.loads(path.read_text())
assert expected['current']['source_run_ids'] == ['seed-0', 'seed-1', 'seed-2']
assert load_baseline(path.parent, path.stem) == expected
assert list_baselines(path.parent) == [expected]
for action in ('show', 'list'):
    args = ['baseline', action, '--baseline-dir', str(path.parent)]
    if action == 'show':
        args += ['--key', path.stem]
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        main(args)
    assert json.loads(output.getvalue()) == (expected if action == 'show' else [expected])
""", str(path)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert path.read_bytes() == before


def test_registry_archives_recompute_without_fcntl_or_original_inputs(
    tmp_path, template
):
    root = tmp_path / "source"
    _, confirmation = chain(root, template, directory=root / "baselines")
    portable = tmp_path / "portable"
    shutil.copytree(confirmation, portable)
    shutil.rmtree(root)
    result = subprocess.run(
        [sys.executable, "-c", """
import json, sys
from pathlib import Path
sys.modules['fcntl'] = None
from memory_bench_platform.flywheel.compare import recompute_comparison
root = Path(sys.argv[1])
for path in (root / 'inputs/discovery', root):
    saved = json.loads((path / 'compare.json').read_text())
    assert saved['total_verdict'] == 'improved'
    assert saved['inputs']['baseline_registry']
    assert recompute_comparison(path) == saved
""", str(portable)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_promotion_without_fcntl_fails_before_registry_writes(tmp_path, template):
    source = experiment(tmp_path / "seed", template, "seed")
    directory = tmp_path / "baselines"
    result = subprocess.run(
        [sys.executable, "-c", """
import sys
from pathlib import Path
sys.modules['fcntl'] = None
from memory_bench_platform.flywheel.baseline import force_promote
source, directory = map(Path, sys.argv[1:])
try:
    force_promote([source], cwd=source.parent, directory=directory, reason='reference')
except ModuleNotFoundError as error:
    assert error.name == 'fcntl'
else:
    raise AssertionError('promotion must not write without the required lock')
assert not directory.exists()
""", str(source), str(directory)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert not directory.exists()
