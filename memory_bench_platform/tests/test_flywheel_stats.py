"""Behavioral checks for the fixed-run and run/request statistical estimands."""

import json
import math
import os
import random
import subprocess
import sys

import pytest

from memory_bench_platform.flywheel.stats import (
    bootstrap_delta,
    bootstrap_quality,
    exact_mcnemar_worse,
    percentile,
    sample_durations,
)


def quality(baseline, candidate, **kwargs):
    options = dict(margin=0.01, alpha=0.05, min_runs=3, seed=19)
    options.update(kwargs)
    return bootstrap_quality(baseline, candidate, **options)


@pytest.mark.parametrize(
    "values,q,want",
    [
        ([], 0.95, None),
        ([10], 0, 10),
        ([10], 1, 10),
        ([10, 0], 0.95, 9.5),
        ([1, 2, 3, 4], 0.5, 2.5),
        ([-10, 10], 0.25, -5),
        ([1, 2], 0, 1),
        ([1, 2], 1, 2),
    ],
)
def test_percentile_interpolates_order_statistics(values, q, want):
    assert percentile(values, q) == want


@pytest.mark.parametrize(
    "candidate,margin,gate",
    [
        (0.86, 0.01, "regressed"),
        (0.9, 0.01, "passed"),
        (0.895, 0.01, "passed"),
        (0.91, 0.01, "passed"),
        (0.89, 0.01, "inconclusive"),
        (0.9, 0, "inconclusive"),
    ],
)
def test_quality_uses_magnitude_and_strict_noninferiority_boundary(
    candidate, margin, gate
):
    result = quality([0.9] * 3, [candidate] * 3, margin=margin)
    assert result["gate"] == gate
    assert result["delta_quality"] == pytest.approx(candidate - 0.9)
    assert result["lower_bound"] == pytest.approx(candidate - 0.9)
    assert result["upper_bound"] == pytest.approx(candidate - 0.9)
    assert result["degenerate"] is True
    assert result["method"]


def test_exact_boundary_does_not_pass_or_regress():
    assert quality([0.5] * 3, [0.375] * 3, margin=0.125)["gate"] == "inconclusive"


@pytest.mark.parametrize(
    "baseline,candidate,margin,runs",
    [(0.95, 0.94, 0.01, 3), (0.96, 0.95, 0.01, 3), (0.9, 0.8999, 0.0001, 4)],
)
def test_decimal_quality_boundaries_are_inconclusive(baseline, candidate, margin, runs):
    result = quality([baseline] * runs, [candidate] * runs, margin=margin)
    assert result["gate"] == "inconclusive"
    assert result["delta_quality"] == -margin
    assert result["lower_bound"] == result["upper_bound"] == -margin
    assert result["method"] == "run-mean-bootstrap-one-sided/v2"


@pytest.mark.parametrize("direction,want", [(0, "regressed"), (math.inf, "passed")])
def test_decimal_boundary_distinguishes_adjacent_margins(direction, want):
    margin = math.nextafter(0.01, direction)
    assert quality([0.95] * 3, [0.94] * 3, margin=margin)["gate"] == want


@pytest.mark.parametrize("direction,want", [(0, "regressed"), (math.inf, "passed")])
def test_decimal_boundary_distinguishes_adjacent_scores(direction, want):
    candidate = math.nextafter(0.94, direction)
    assert quality([0.95] * 3, [candidate] * 3)["gate"] == want


def test_quality_delta_subtracts_exact_decimal_run_means():
    assert quality([0.03, 0, 1], [0, 0, 1])["delta_quality"] == -0.01


@pytest.mark.parametrize("nb,nc", [(0, 3), (3, 0), (1, 3), (3, 2), (2, 2)])
def test_insufficient_complete_runs_have_no_quality_bounds(nb, nc):
    result = quality([0.9] * nb, [0.8] * nc)
    assert result["gate"] == "inconclusive"
    assert result["lower_bound"] is None and result["upper_bound"] is None
    assert result["degenerate"] is None
    assert result["delta_quality"] == (pytest.approx(-0.1) if nb and nc else None)


def test_custom_minimum_requires_that_many_runs():
    assert quality([0.9] * 3, [0.9] * 3, min_runs=4)["gate"] == "inconclusive"


def test_quality_reweights_full_run_scores_and_uses_one_sided_quantiles():
    # Each draw averages three whole runs. Candidate is constant, baseline
    # resampled means are 0, 1/3, 2/3, 1 with probabilities 1,6,12,8 / 27.
    result = quality([0, 1, 1], [0.5] * 3, alpha=0.05)
    assert result["delta_quality"] == pytest.approx(-1 / 6)
    assert result["lower_bound"] == -0.5
    assert result["upper_bound"] == pytest.approx(1 / 6)
    assert result["degenerate"] is False
    assert result["gate"] == "inconclusive"


def test_mcnemar_is_one_sided_diagnostic_and_does_not_excuse_quality_loss():
    baseline = {str(i): 1 for i in range(100)}
    candidate = {**baseline, **{str(i): 0 for i in range(4)}}
    diagnostic = exact_mcnemar_worse(baseline, candidate)
    assert diagnostic["paired_count"] == 100
    assert diagnostic["lost"] == 4 and diagnostic["gained"] == 0
    assert diagnostic["p_value"] == 0.0625
    assert exact_mcnemar_worse(candidate, baseline)["p_value"] == 1
    assert quality([0.9] * 3, [0.86] * 3)["gate"] == "regressed"
    # Nine small gains cannot hide one large loss in the actual primary score.
    assert quality([0.5] * 3, [0.459] * 3)["gate"] == "regressed"


def test_mcnemar_uses_common_case_ids_and_handles_no_discordance():
    assert exact_mcnemar_worse({"a": 1, "b": 0}, {"a": 1, "b": 0})["p_value"] == 1
    assert exact_mcnemar_worse({"a": 1}, {"b": 0})["p_value"] is None
    result = exact_mcnemar_worse({"a": 1, "b": 0, "extra": 1}, {"a": 0, "b": 1})
    assert result["paired_count"] == 2 and result["p_value"] == 0.75


def test_mcnemar_large_discordance_avoids_float_overflow():
    a = {str(i): 1 for i in range(2000)}
    b = {str(i): 0 for i in range(2000)}
    assert 0 <= exact_mcnemar_worse(a, b)["p_value"] <= 1
    assert exact_mcnemar_worse(b, a)["p_value"] == 1


def test_quality_is_reproducible_under_run_reordering_without_global_rng_changes():
    a = [0.51, 0.62, 0.73, 0.84, 0.95]
    b = [0.53, 0.65, 0.74, 0.85, 0.96]
    state = random.getstate()
    first = quality(a, b, seed=1, iterations=257)
    assert quality(a[::-1], b[2:] + b[:2], seed=1, iterations=257) == first
    assert random.getstate() == state
    other = quality(a, b, seed=2, iterations=257)
    assert (first["lower_bound"], first["upper_bound"]) != (
        other["lower_bound"],
        other["upper_bound"],
    )


@pytest.mark.parametrize("runs", [[[1] * 100, [100]], [[1, 100]]])
def test_latency_bootstrap_resamples_both_runs_and_requests(runs):
    # Outer-cluster resampling reaches an all-100 run. Inner-request resampling
    # of one [1,100] run reaches [1,1] and [100,100]. Both yield these CI ends.
    result = bootstrap_delta(runs, [[10]], q=0.5, seed=42)
    assert result["ci95"] == pytest.approx([-0.9, 9])
    if len(runs) == 2:
        assert result["baseline"] == 1  # pooled requests, not mean run medians
        assert result["candidate"] == 10 and result["delta_rel"] == 9
    else:
        assert result["baseline"] == 50.5
        assert result["delta_rel"] == pytest.approx(10 / 50.5 - 1)


def test_latency_point_and_constant_confidence_interval():
    result = bootstrap_delta([[10, 10], [10]], [[8, 8], [8]], q=0.95, seed=1)
    assert result["baseline"] == 10 and result["candidate"] == 8
    assert result["delta_rel"] == pytest.approx(-0.2)
    assert result["ci95"] == pytest.approx([-0.2, -0.2])


def test_latency_is_invariant_to_anonymous_run_and_request_order():
    a = [[1, 4, 8], [2, 5], [3, 6, 9]]
    b = [[1, 3, 6], [2, 4], [3, 5, 8]]
    before = random.getstate()
    result = bootstrap_delta(a, b, q=0.95, seed=41, iterations=257)
    assert (
        bootstrap_delta(
            [r[::-1] for r in a[::-1]], b[1:] + b[:1], q=0.95, seed=41, iterations=257
        )
        == result
    )
    assert random.getstate() == before


@pytest.mark.parametrize(
    "a,b",
    [([], [[1]]), ([[1]], []), ([[0]], [[1]]), ([[0, 1]], [[1]]), ([[1], []], [[2]])],
)
def test_missing_data_or_zero_bootstrap_denominators_leave_latency_ci_unavailable(a, b):
    result = bootstrap_delta(a, b, q=0.5, seed=1)
    assert result["ci95"] is None
    json.dumps(result, allow_nan=False)


def test_unrepresentable_relative_change_stays_unavailable():
    result = bootstrap_delta([[1e-300]], [[1e300]], q=0.95, seed=1)
    assert result["delta_rel"] is None and result["ci95"] is None


def test_duration_retention_is_bounded_deterministic_and_keeps_event_order():
    values = list(range(10001))
    before = random.getstate()
    retained, truncated = sample_durations(
        values, run_id="run-1", metric="recall.p95_ms"
    )
    assert len(retained) == 10000 and truncated is True
    assert len(set(retained)) == 10000 and retained == sorted(retained)
    assert sample_durations(values, run_id="run-1", metric="recall.p95_ms") == (
        retained,
        True,
    )
    assert random.getstate() == before and len(values) == 10001
    small, _ = sample_durations(values, run_id="run-1", metric="m", limit=32)
    assert sample_durations(values, run_id="run-2", metric="m", limit=32)[0] != small
    assert (
        sample_durations(values, run_id="run-1", metric="other", limit=32)[0] != small
    )
    assert sample_durations([3, 1, 2], run_id="r", metric="m") == ([3, 1, 2], False)
    assert sample_durations([], run_id="r", metric="m") == ([], False)


def test_determinism_does_not_depend_on_python_hash_seed():
    code = """import json
from memory_bench_platform.flywheel.stats import sample_durations, bootstrap_quality
print(json.dumps([sample_durations(list(range(50)),run_id='r',metric='m',limit=8),
bootstrap_quality([.5,.6,.7],[.6,.7,.8],margin=.01,alpha=.05,min_runs=3,seed=1,iterations=64)]))
"""
    outputs = [
        subprocess.check_output(
            [sys.executable, "-c", code],
            env={**os.environ, "PYTHONHASHSEED": s},
            text=True,
        )
        for s in ("1", "999")
    ]
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize(
    "bad", [float("nan"), float("inf"), float("-inf"), True, "1", None]
)
def test_invalid_observations_are_rejected_without_echoing_values(bad):
    for operation in (
        lambda: percentile([bad], 0.5),
        lambda: sample_durations([bad], run_id="r", metric="m"),
        lambda: quality([bad] * 3, [0.5] * 3),
        lambda: bootstrap_delta([[bad]], [[1]], q=0.95, seed=1),
    ):
        with pytest.raises(ValueError):
            operation()


@pytest.mark.parametrize("bad", [-0.01, 1.01])
def test_quality_scores_are_probabilities(bad):
    with pytest.raises(ValueError):
        quality([bad] * 3, [0.5] * 3)


def test_negative_latency_is_invalid_but_generic_percentiles_allow_signed_deltas():
    assert percentile([-1, 1], 0.5) == 0
    with pytest.raises(ValueError):
        sample_durations([-1], run_id="r", metric="m")
    with pytest.raises(ValueError):
        bootstrap_delta([[-1]], [[1]], q=0.95, seed=1)


@pytest.mark.parametrize("q", [-0.1, 1.1, float("nan"), True, "0.5"])
def test_invalid_quantiles_are_rejected_even_for_empty_samples(q):
    with pytest.raises(ValueError):
        percentile([], q)
    with pytest.raises(ValueError):
        bootstrap_delta([], [], q=q, seed=1)


@pytest.mark.parametrize(
    "options",
    [
        dict(margin=-0.1),
        dict(margin=1.1),
        dict(alpha=0),
        dict(alpha=0.5),
        dict(alpha=float("nan")),
        dict(min_runs=2),
        dict(min_runs=True),
        dict(seed=True),
        dict(seed=1.5),
        dict(iterations=0),
        dict(iterations=True),
    ],
)
def test_invalid_quality_parameters_are_rejected(options):
    with pytest.raises(ValueError):
        quality([0.5] * 3, [0.5] * 3, **options)


@pytest.mark.parametrize(
    "options",
    [dict(seed=True), dict(seed=1.5), dict(iterations=0), dict(iterations=True)],
)
def test_invalid_latency_parameters_are_rejected(options):
    with pytest.raises(ValueError):
        bootstrap_delta([[1]], [[2]], q=0.95, **{"seed": 1, **options})


@pytest.mark.parametrize(
    "options",
    [
        dict(limit=0),
        dict(limit=10001),
        dict(limit=True),
        dict(run_id=""),
        dict(metric=""),
    ],
)
def test_invalid_sampling_parameters_are_rejected(options):
    with pytest.raises(ValueError):
        sample_durations([1], **{"run_id": "r", "metric": "m", **options})


@pytest.mark.parametrize("bad", [-1, 2, 0.5, True])
def test_mcnemar_rejects_nonbinary_scores(bad):
    with pytest.raises(ValueError):
        exact_mcnemar_worse({"a": bad}, {"a": 1})


@pytest.mark.parametrize("value,q", [(0.295, 0.95), (5e-324, 0.5)])
def test_percentile_of_constant_samples_is_exactly_constant(value, q):
    assert percentile([value, value], q) == value


def test_percentile_stays_between_neighboring_finite_endpoints():
    lo = 0.007
    hi = math.nextafter(lo, math.inf)
    assert lo <= percentile([lo, hi], 0.05) <= hi
    largest = float.fromhex("0x1.fffffffffffffp+1023")
    assert percentile([-largest, largest], 0.5) == 0


def test_degenerate_bootstrap_intervals_are_ordered_and_constant():
    result = quality([0] * 3, [0.003] * 3, margin=0)
    assert result["lower_bound"] == result["upper_bound"]
    assert result["lower_bound"] == pytest.approx(0.003)
    latency = bootstrap_delta([[1000]] * 3, [[49]] * 3, q=0.95, seed=1)
    assert latency["ci95"] == [-0.951, -0.951]


@pytest.mark.parametrize(
    "baseline,candidate,margin,want",
    [
        (0.5, 0.5, 1e-20, "passed"),
        (0, 1e-20, 0, "passed"),
        (2e-20, 1e-20, 2e-20, "passed"),
        (2e-20, 1e-20, 0.5e-20, "regressed"),
    ],
)
def test_tiny_valid_scores_and_margins_follow_strict_gate(
    baseline, candidate, margin, want
):
    assert quality([baseline] * 3, [candidate] * 3, margin=margin)["gate"] == want
