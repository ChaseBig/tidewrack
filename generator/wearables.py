"""Synthetic daily wearable series (HRV, resting heart rate, steps).

The scenario that matters most: data that stops syncing several days before
"today". An AI answer about "the last 7 days" must not hide that gap.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

METRICS: dict[str, tuple[str, float, float]] = {
    # metric: (unit, typical mean, day-to-day spread)
    "hrv_sdnn": ("ms", 48.0, 8.0),
    "resting_hr": ("bpm", 58.0, 3.0),
    "steps": ("steps", 7000.0, 2500.0),
}


@dataclass(frozen=True)
class Series:
    metric: str
    unit: str
    points: tuple[tuple[date, Optional[float]], ...]

    @property
    def last_reading(self) -> Optional[date]:
        days = [d for d, v in self.points if v is not None]
        return max(days) if days else None

    def window_average(self, end: date, days: int) -> Optional[float]:
        if days < 1:
            raise ValueError("days must be at least 1")
        vals = [v for d, v in self.points if v is not None and end - timedelta(days=days - 1) <= d <= end]
        return sum(vals) / len(vals) if vals else None


def daily_series(
    seed: int,
    metric: str,
    as_of: date,
    days: int = 40,
    stale_days: int = 0,
    missing_rate: float = 0.1,
) -> Series:
    """Daily values ending at as_of. The last stale_days are empty; other days go missing at missing_rate."""
    if metric not in METRICS:
        raise KeyError(f"unknown metric {metric!r}; known: {', '.join(METRICS)}")
    if days < 1 or not 0 <= stale_days < days:
        raise ValueError("need days >= 1 and 0 <= stale_days < days")
    if not 0 <= missing_rate < 1:
        raise ValueError("missing_rate must be in [0, 1)")
    unit, mean, spread = METRICS[metric]
    rng = random.Random(seed)
    start = as_of - timedelta(days=days - 1)
    points: list[tuple[date, Optional[float]]] = []
    for i in range(days):
        d = start + timedelta(days=i)
        if i >= days - stale_days or rng.random() < missing_rate:
            points.append((d, None))
            continue
        v = max(0.0, rng.gauss(mean, spread))
        points.append((d, round(v) if metric == "steps" else round(v, 2)))
    if all(v is None for _, v in points):
        raise ValueError("settings produced a series with no readings")
    return Series(metric, unit, tuple(points))
