"""Small statistics for the suites, in plain Python, checkable by hand.

Specs: m5-evals (scope 2), m6-comparison-security (scope 1).
"""

import math
import random
from collections.abc import Callable, Sequence

RESAMPLES = 2_000
SEED = 2026


def mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else math.nan


def bootstrap[T](
    items: Sequence[T],
    statistic: Callable[[Sequence[T]], float],
    *,
    resamples: int = RESAMPLES,
    seed: int = SEED,
    level: float = 0.95,
) -> tuple[float, float] | None:
    """A percentile bootstrap interval for `statistic`, resampling `items`; None for fewer than
    two. Items that belong together (the claims of a page) must be one item."""
    if len(items) < 2:
        return None
    rng = random.Random(seed)  # noqa: S311 - reproducible resampling, not security
    size = len(items)
    values = sorted(statistic(rng.choices(items, k=size)) for _ in range(resamples))
    tail = (1 - level) / 2
    return (
        values[math.floor(tail * (resamples - 1))],
        values[math.ceil((1 - tail) * (resamples - 1))],
    )


def bootstrap_mean(
    values: Sequence[float], *, resamples: int = RESAMPLES, seed: int = SEED, level: float = 0.95
) -> tuple[float, float] | None:
    return bootstrap(values, mean, resamples=resamples, seed=seed, level=level)


def sign_test(wins: int, losses: int) -> float:
    """The two-sided p-value of `wins` against `losses` if both were equally likely. Drop ties
    before calling."""
    n = wins + losses
    tail = sum(math.comb(n, k) for k in range(min(wins, losses) + 1)) / 2**n
    return min(1.0, 2 * tail)


def percentile(values: Sequence[float], q: float) -> float:
    """The `q` quantile (0 to 1), interpolated between the two nearest values."""
    if not values:
        return math.nan
    ordered = sorted(values)
    position = q * (len(ordered) - 1)
    low = math.floor(position)
    high = math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)
