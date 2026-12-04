"""Deterministic primitives; archive validity and promotion remain caller concerns.

Quality estimates the difference of mean full-run primary scores. Its bounds
are separate one-sided percentile bounds. Latency estimates a pooled-request
quantile with a two-stage (run, then request) percentile bootstrap.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
import hashlib
import json
import math
import random

QUALITY_METHOD = "run-mean-bootstrap-one-sided/v2"
LATENCY_METHOD = "run-request-percentile-bootstrap/v1"
MCNEMAR_METHOD = "exact-mcnemar-worse/v1"


def _number(value, *, low=None, high=None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("invalid_numeric_input")
    try:
        result = float(value)
    except OverflowError:
        raise ValueError("invalid_numeric_input") from None
    if (
        not math.isfinite(result)
        or (low is not None and result < low)
        or (high is not None and result > high)
    ):
        raise ValueError("invalid_numeric_input")
    return result


def _numbers(values, *, low=None, high=None) -> list[float]:
    if isinstance(values, (str, bytes, bytearray)) or not isinstance(values, Sequence):
        raise ValueError("invalid_samples")
    return [_number(value, low=low, high=high) for value in values]


def _integer(value, *, low=None, high=None) -> None:
    if (
        type(value) is not int
        or (low is not None and value < low)
        or (high is not None and value > high)
    ):
        raise ValueError("invalid_parameter")


def _rng(*parts) -> random.Random:
    encoded = json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode(
        "ascii"
    )
    return random.Random(int.from_bytes(hashlib.sha256(encoded).digest(), "big"))


def _quantile_sorted(
    values: Sequence[float | Fraction], q: float | Fraction
) -> float | Fraction | None:
    if not values:
        return None
    position = (len(values) - 1) * q
    left = math.floor(position)
    right = math.ceil(position)
    if left == right:
        return values[left]
    fraction = position - left
    if values[left] == values[right]:
        return values[left]
    if (values[left] >= 0) == (values[right] >= 0):
        return values[left] + (values[right] - values[left]) * fraction
    return (1 - fraction) * values[left] + fraction * values[right]


def percentile(values: Sequence[float], q: float) -> float | None:
    """Linearly interpolate ranks (n-1)*q; empty samples have no percentile."""
    q = _number(q, low=0, high=1)
    return _quantile_sorted(sorted(_numbers(values)), q)


def sample_durations(
    values: Sequence[float], *, run_id: str, metric: str, limit: int = 10000
) -> tuple[list[float], bool]:
    """Retain at most limit finite nonnegative samples in original event order.

    Sampling never changes full request counts or success rates. The caller
    must archive those independently from these retained latency observations.
    """
    _integer(limit, low=1, high=10000)
    if (
        not isinstance(run_id, str)
        or not run_id
        or not isinstance(metric, str)
        or not metric
    ):
        raise ValueError("invalid_parameter")
    data = _numbers(values, low=0)
    if len(data) <= limit:
        return data, False
    indices = _rng("duration-sample/v1", run_id, metric).sample(range(len(data)), limit)
    return [data[index] for index in sorted(indices)], True


def _binomial_half_lower(n: int, k: int) -> float:
    # Integer recurrence avoids factorial/float overflow for large discordance.
    total, term = 0, 1
    for index in range(k + 1):
        total += term
        term = term * (n - index) // (index + 1)
    return total / (1 << n)


def exact_mcnemar_worse(
    baseline: Mapping[str, int], candidate: Mapping[str, int]
) -> dict:
    """One-sided exact discordant-pair diagnostic on common case IDs only.

    Lost = baseline correct / candidate wrong. p_value is P(Bin(n,.5)>=lost).
    No common cases gives no p-value; no discordance among paired cases gives 1.
    Neither this diagnostic nor its p-value can establish noninferiority.
    """
    for scores in (baseline, candidate):
        if not isinstance(scores, Mapping) or any(
            not isinstance(key, str) or type(value) is not int or value not in (0, 1)
            for key, value in scores.items()
        ):
            raise ValueError("invalid_binary_scores")
    paired = baseline.keys() & candidate.keys()
    lost = sum(baseline[key] == 1 and candidate[key] == 0 for key in paired)
    gained = sum(baseline[key] == 0 and candidate[key] == 1 for key in paired)
    n = lost + gained
    if not paired:
        p_value = None
    elif gained <= n // 2:
        p_value = _binomial_half_lower(n, gained)
    else:
        p_value = 1 - _binomial_half_lower(n, lost - 1)
    return dict(
        paired_count=len(paired),
        lost=lost,
        gained=gained,
        p_value=p_value,
        method=MCNEMAR_METHOD,
    )


def bootstrap_quality(
    baseline: Sequence[float],
    candidate: Sequence[float],
    *,
    margin: float,
    alpha: float,
    min_runs: int,
    seed: int,
    iterations: int = 2000,
) -> dict:
    """Bootstrap full-run mean scores, never individual cases or sign counts.

    Fewer than min_runs scores on either side yields only an observed delta.
    Empirical degeneracy is reported; small cohorts still limit inference.
    Positive custom iteration counts are supported, while production policy
    fixes 2000. Scores and parameters use their archived decimal representations
    for exact means, quantiles and gate comparisons; only output is rounded.
    The method ID must change if the sampling or arithmetic algorithm changes.
    """
    margin = _number(margin, low=0, high=1)
    alpha = _number(alpha)
    if not 0 < alpha < 0.5:
        raise ValueError("invalid_parameter")
    _integer(min_runs, low=3)
    _integer(seed)
    _integer(iterations, low=1)
    a = sorted(_numbers(baseline, low=0, high=1))
    b = sorted(_numbers(candidate, low=0, high=1))
    result = dict(
        delta_quality=None,
        lower_bound=None,
        upper_bound=None,
        method=QUALITY_METHOD,
        degenerate=None,
        gate="inconclusive",
    )
    if not a or not b:
        return result
    # Common integer units retain exact decimal scores without performing
    # rational arithmetic for every sampled run. All deltas share a denominator.
    scores = [Fraction(str(value)) for value in a + b]
    scale = math.lcm(*(score.denominator for score in scores))
    units = [score.numerator * (scale // score.denominator) for score in scores]
    a_units, b_units = units[: len(a)], units[len(a) :]
    denominator = scale * len(a) * len(b)
    result["delta_quality"] = float(
        Fraction(sum(b_units) * len(a) - sum(a_units) * len(b), denominator)
    )
    if len(a) < min_runs or len(b) < min_runs:
        return result
    rng_a, rng_b = _rng(QUALITY_METHOD, seed, "baseline"), _rng(
        QUALITY_METHOD, seed, "candidate"
    )
    distribution = sorted(
        sum(rng_b.choices(b_units, k=len(b))) * len(a)
        - sum(rng_a.choices(a_units, k=len(a))) * len(b)
        for _ in range(iterations)
    )
    alpha = Fraction(str(alpha))
    lower = Fraction(_quantile_sorted(distribution, alpha), denominator)
    upper = Fraction(_quantile_sorted(distribution, 1 - alpha), denominator)
    result.update(
        lower_bound=float(lower),
        upper_bound=float(upper),
        degenerate=distribution[0] == distribution[-1],
    )
    margin = Fraction(str(margin))
    if lower > -margin:
        result["gate"] = "passed"
    elif upper < -margin:
        result["gate"] = "regressed"
    return result


def _runs(values: Sequence[Sequence[float]]) -> list[list[float]]:
    if isinstance(values, (str, bytes, bytearray)) or not isinstance(values, Sequence):
        raise ValueError("invalid_samples")
    # Canonical anonymous run contents retain all duplicates and run boundaries.
    return sorted(sorted(_numbers(run, low=0)) for run in values)


def _resample_quantile(runs, rng, q):
    samples = [
        value
        for run in rng.choices(runs, k=len(runs))
        for value in rng.choices(run, k=len(run))
    ]
    return _quantile_sorted(sorted(samples), q)


def _relative(baseline, candidate):
    if baseline is None or candidate is None or baseline == 0:
        return None
    value = candidate / baseline - 1
    return value if math.isfinite(value) else None


def bootstrap_delta(
    baseline: Sequence[Sequence[float]],
    candidate: Sequence[Sequence[float]],
    *,
    q: float,
    seed: int,
    iterations: int = 2000,
) -> dict:
    """Pooled-request quantiles and a two-sided 95% run/request bootstrap CI.

    An empty run or undefined bootstrap denominator leaves CI unavailable.
    Invalid replicates are never silently dropped. Single-run CIs are only
    descriptive; the caller owns evidence-strength and protocol checks.
    """
    q = _number(q, low=0, high=1)
    _integer(seed)
    _integer(iterations, low=1)
    a, b = _runs(baseline), _runs(candidate)
    point_a = _quantile_sorted(sorted(value for run in a for value in run), q)
    point_b = _quantile_sorted(sorted(value for run in b for value in run), q)
    relative = _relative(point_a, point_b)
    result = dict(baseline=point_a, candidate=point_b, delta_rel=relative, ci95=None)
    if relative is None or not all(a) or not all(b):
        return result
    rng_a, rng_b = _rng(LATENCY_METHOD, seed, "baseline"), _rng(
        LATENCY_METHOD, seed, "candidate"
    )
    distribution = []
    for _ in range(iterations):
        delta = _relative(
            _resample_quantile(a, rng_a, q), _resample_quantile(b, rng_b, q)
        )
        if delta is None:
            return result
        distribution.append(delta)
    distribution.sort()
    result["ci95"] = [
        _quantile_sorted(distribution, 0.025),
        _quantile_sorted(distribution, 0.975),
    ]
    return result
