"""Whether a topic is rising or falling: this week's count against the weeks before it.

A count of questions in a week is treated as Poisson, so its natural week-to-week spread is about the square root
of its mean. A topic is ``rising`` when this week is at least ``min_count``, half as much again as the baseline's
mean and ``SPREADS`` spreads above it; ``falling`` is the mirror image, down to half or less from a baseline of at
least half of ``min_count`` (the spread already keeps a few questions a week from falling to none). Anything else
is ``steady``, as is a topic with fewer than ``MIN_HISTORY`` weeks of history, so a new agent's first busy week is
not read as a rise. Intercom's Trends compares each week with the 12 before it;
here the baseline is ``ANALYTICS_TREND_WEEKS`` weeks, which ``ANALYTICS_RETENTION_DAYS`` must cover.
"""

from __future__ import annotations

import math
from typing import Optional, Sequence

#: Weeks of history a trend needs.
MIN_HISTORY = 2
#: How many natural spreads (square roots of the mean) a change must be.
SPREADS = 2.0
#: How much a change must be against the mean: up by half, or down by half.
RISE_RATIO = 1.5
FALL_RATIO = 0.5

RISING = "rising"
FALLING = "falling"
STEADY = "steady"


def classify(current: float, history: Sequence[float], min_count: float) -> str:
    """``rising``, ``falling`` or ``steady``; see the module docstring.

    Args:
        current: This week's count (or expected count, a sum of probabilities).
        history: The counts of the weeks before, any order.
        min_count: Fewest questions a rising week needs; a falling topic's baseline needs half as many.

    Returns:
        The trend.
    """
    if len(history) < MIN_HISTORY:
        return STEADY
    mean = sum(history) / len(history)
    spread = math.sqrt(max(mean, 1.0))
    if current >= min_count and current >= RISE_RATIO * mean and current - mean >= SPREADS * spread:
        return RISING
    if mean >= min_count / 2 and current <= FALL_RATIO * mean and mean - current >= SPREADS * spread:
        return FALLING
    return STEADY


def change(current: float, history: Sequence[float]) -> Optional[float]:
    """This week against the baseline's mean, as a fraction (``0.5`` is up 50%); ``None`` without a baseline.

    Args:
        current: This week's count.
        history: The counts of the weeks before.

    Returns:
        The relative change, or ``None`` when there is no history or its mean is 0.
    """
    if not history:
        return None
    mean = sum(history) / len(history)
    if mean <= 0:
        return None
    return (current - mean) / mean
