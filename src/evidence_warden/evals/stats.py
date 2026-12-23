"""Small statistics for the suites (spec: m5-evals, scope 2). Plain Python, checkable by hand."""

import math
import random
from collections.abc import Sequence

RESAMPLES = 2_000
SEED = 2026


def mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else math.nan


def bootstrap_mean(
    values: Sequence[float], *, resamples: int = RESAMPLES, seed: int = SEED, level: float = 0.95
) -> tuple[float, float] | None:
    """A percentile bootstrap interval for the mean; None for fewer than two values."""
    if len(values) < 2:
        return None
    rng = random.Random(seed)  # noqa: S311 - reproducible resampling, not security
    size = len(values)
    means = sorted(sum(rng.choices(values, k=size)) / size for _ in range(resamples))
    tail = (1 - level) / 2
    return (
        means[math.floor(tail * (resamples - 1))],
        means[math.ceil((1 - tail) * (resamples - 1))],
    )


def percentile(values: Sequence[float], q: float) -> float:
    """The `q` quantile (0 to 1), interpolated between the two nearest values."""
    if not values:
        return math.nan
    ordered = sorted(values)
    position = q * (len(ordered) - 1)
    low = math.floor(position)
    high = math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)
