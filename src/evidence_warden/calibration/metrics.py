"""Agreement between the owner's labels and the verifier's (spec: m3-verify, scope 11).

Pairs are `(owner, verifier)`. Plain Python, so the numbers can be checked by hand.
"""

import math
import random
from collections import Counter
from collections.abc import Sequence

from evidence_warden.agents.schemas import LABELS

Pair = tuple[str, str]

BOOTSTRAP_RESAMPLES = 2_000
BOOTSTRAP_SEED = 2026


def confusion(pairs: Sequence[Pair], labels: Sequence[str] = LABELS) -> dict[str, dict[str, int]]:
    """Counts with the owner's label as the row and the verifier's as the column."""
    counts = Counter(pairs)
    return {row: {col: counts[(row, col)] for col in labels} for row in labels}


def agreement(pairs: Sequence[Pair]) -> float:
    return sum(a == b for a, b in pairs) / len(pairs) if pairs else math.nan


def kappa(pairs: Sequence[Pair]) -> float:
    """Cohen's kappa: agreement beyond what the two label frequencies give by chance.

    When chance agreement is total (both sides used one and the same label), kappa is undefined;
    it is reported as NaN.
    """
    n = len(pairs)
    if n == 0:
        return math.nan
    observed = agreement(pairs)
    rows = Counter(a for a, _ in pairs)
    cols = Counter(b for _, b in pairs)
    expected = sum(rows[label] * cols[label] for label in rows) / (n * n)
    if expected >= 1:
        return math.nan
    return (observed - expected) / (1 - expected)


def bootstrap_kappa(
    pairs: Sequence[Pair],
    *,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
    level: float = 0.95,
) -> tuple[float, float]:
    """A percentile bootstrap interval for kappa; resamples where kappa is undefined are skipped."""
    if not pairs:
        return math.nan, math.nan
    rng = random.Random(seed)  # noqa: S311 - reproducible resampling, not security
    values = sorted(
        value
        for value in (kappa(rng.choices(pairs, k=len(pairs))) for _ in range(resamples))
        if not math.isnan(value)
    )
    if not values:
        return math.nan, math.nan
    tail = (1 - level) / 2
    low = values[math.floor(tail * (len(values) - 1))]
    high = values[math.ceil((1 - tail) * (len(values) - 1))]
    return low, high


def precision_recall(pairs: Sequence[Pair], positive: str = "contradicted") -> tuple[float, float]:
    """The verifier's precision and recall for `positive`, taking the owner's label as truth.
    NaN where the denominator is zero."""
    flagged = [a for a, b in pairs if b == positive]
    actual = [b for a, b in pairs if a == positive]
    precision = sum(a == positive for a in flagged) / len(flagged) if flagged else math.nan
    recall = sum(b == positive for b in actual) / len(actual) if actual else math.nan
    return precision, recall
