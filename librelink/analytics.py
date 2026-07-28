"""
Clinical CGM analytics (GUI-free, dependency-light).

Postprocessing over a list of :class:`~librelink.client.GlucoseReading` that
follows the international consensus on CGM data interpretation
(Battelino et al., *Diabetes Care* 2019):

* **Time in Ranges** – the five standard glucose bands (very low / low /
  in range / high / very high), time-weighted with a gap cap so periods when
  the app was not running do not distort the split.
* **AGP (Ambulatory Glucose Profile)** – every day collapsed into a single
  24-hour window as per-time-of-day percentile bands (5 / 25 / 50 / 75 / 95).
* **Event detection** – discrete hypo/hyper episodes (a run past a threshold
  lasting at least a minimum duration).
* **Data coverage** – how much of the period the sensor actually reported,
  which gates whether the other numbers are trustworthy.

Everything here is pure Python (no numpy/matplotlib), so it can be reused by any
frontend or a headless report generator.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple

from .client import GlucoseReading, MGDL_PER_MMOL

# --------------------------------------------------------------------------- #
# Standard clinical thresholds (mg/dL)
# --------------------------------------------------------------------------- #

# Consensus glucose-range boundaries. A reading falls into exactly one band:
#   very low  : v < 54
#   low       : 54 <= v < 70
#   in range  : 70 <= v <= 180
#   high      : 180 < v <= 250
#   very high : v > 250
VERY_LOW_MGDL = 54.0
LOW_MGDL = 70.0
HIGH_MGDL = 180.0
VERY_HIGH_MGDL = 250.0

# "Time in tight range" (a newer, stricter target band).
TIGHT_LOW_MGDL = 70.0
TIGHT_HIGH_MGDL = 140.0

# Ordered band keys (glucose ascending) with display labels and a colour that
# harmonises with the app's existing measurement palette (reds = low, green =
# in range, ambers/oranges = high).
BAND_KEYS = ["very_low", "low", "in_range", "high", "very_high"]
BAND_LABELS: Dict[str, str] = {
    "very_low": "Very low  (<54)",
    "low": "Low  (54–69)",
    "in_range": "In range  (70–180)",
    "high": "High  (181–250)",
    "very_high": "Very high  (>250)",
}
BAND_COLORS: Dict[str, str] = {
    "very_low": "#8e0000",   # dark red
    "low": "#e53935",        # red
    "in_range": "#2e7d32",   # green (matches MEASUREMENT_COLORS[1])
    "high": "#f9a825",       # amber (matches MEASUREMENT_COLORS[2])
    "very_high": "#ef6c00",  # orange (matches MEASUREMENT_COLORS[3])
}

# Consensus targets for the non-pregnant type-1/type-2 population, used to flag
# whether a computed percentage meets goal (purely informational).
TARGETS = {
    "in_range": (">", 70.0),      # TIR > 70 %
    "below": ("<", 4.0),          # time <70 mg/dL < 4 %
    "very_low": ("<", 1.0),       # time <54 mg/dL < 1 %
    "above": ("<", 25.0),         # time >180 mg/dL < 25 %
    "very_high": ("<", 5.0),      # time >250 mg/dL < 5 %
    "cv": ("<", 36.0),            # coefficient of variation < 36 %
}

# When time-weighting, cap the interval a single reading can "represent" so a
# long gap (app closed) is not counted as hours spent in whatever band the last
# reading happened to be in. Just above the ~15-min graph spacing.
DEFAULT_MAX_GAP_MIN = 16.0


# --------------------------------------------------------------------------- #
# Small statistics helpers (pure Python)
# --------------------------------------------------------------------------- #

def percentile(sorted_values: Sequence[float], p: float) -> Optional[float]:
    """Linear-interpolated percentile of an already-sorted sequence.

    ``p`` is in [0, 100]. Matches numpy's default ('linear') method. Returns
    None for an empty sequence.
    """
    n = len(sorted_values)
    if n == 0:
        return None
    if n == 1:
        return float(sorted_values[0])
    k = (n - 1) * (p / 100.0)
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return float(sorted_values[int(k)])
    return sorted_values[lo] * (hi - k) + sorted_values[hi] * (k - lo)


def _valid(readings: Sequence[GlucoseReading]) -> List[GlucoseReading]:
    """Readings with a usable timestamp and a positive value, oldest first."""
    pts = [r for r in readings if r.timestamp is not None and r.value_mgdl > 0]
    pts.sort(key=lambda r: r.timestamp or datetime.min)
    return pts


def _weights(pts: List[GlucoseReading], max_gap_min: float) -> List[float]:
    """Per-reading time weight in minutes (interval to the next reading, capped).

    ``pts`` must already be sorted and non-empty. The final reading is given the
    median of the capped gaps so it is not double-counted or dropped.
    """
    n = len(pts)
    if n == 1:
        return [max_gap_min]
    gaps: List[float] = []
    weights: List[float] = []
    for i in range(n - 1):
        gap = (pts[i + 1].timestamp - pts[i].timestamp).total_seconds() / 60.0
        gap = max(0.0, gap)
        gaps.append(gap)
        weights.append(min(gap, max_gap_min))
    capped = sorted(min(g, max_gap_min) for g in gaps if g > 0)
    last = capped[len(capped) // 2] if capped else max_gap_min
    weights.append(last)
    return weights


# --------------------------------------------------------------------------- #
# Time in Ranges
# --------------------------------------------------------------------------- #

@dataclass
class TimeInRanges:
    """Time-weighted split of readings across the five standard bands."""

    pct: Dict[str, float]         # band key -> percentage (sums to ~100)
    minutes: Dict[str, float]     # band key -> estimated minutes
    total_minutes: float
    count: int

    @property
    def below_pct(self) -> float:
        """Time below range (<70): very low + low."""
        return self.pct["very_low"] + self.pct["low"]

    @property
    def above_pct(self) -> float:
        """Time above range (>180): high + very high."""
        return self.pct["high"] + self.pct["very_high"]

    @property
    def in_range_pct(self) -> float:
        return self.pct["in_range"]

    def bars(self) -> List[Tuple[str, str, float, str]]:
        """Segments for a stacked bar, glucose-ascending: (key, label, pct, colour)."""
        return [(k, BAND_LABELS[k], self.pct[k], BAND_COLORS[k]) for k in BAND_KEYS]

    def meets(self, key: str) -> Optional[bool]:
        """Whether a value meets its consensus target, or None if no target."""
        target = TARGETS.get(key)
        if not target:
            return None
        op, threshold = target
        value = {
            "in_range": self.in_range_pct,
            "below": self.below_pct,
            "very_low": self.pct["very_low"],
            "above": self.above_pct,
            "very_high": self.pct["very_high"],
        }.get(key)
        if value is None:
            return None
        return value > threshold if op == ">" else value < threshold


def compute_time_in_ranges(
    readings: Sequence[GlucoseReading],
    very_low: float = VERY_LOW_MGDL,
    low: float = LOW_MGDL,
    high: float = HIGH_MGDL,
    very_high: float = VERY_HIGH_MGDL,
    max_gap_min: float = DEFAULT_MAX_GAP_MIN,
) -> Optional[TimeInRanges]:
    """Time-weighted Time-in-Ranges over ``readings``. None if there is no data.

    ``low``/``high`` bound the in-range band and default to the consensus
    70–180 mg/dL; pass the follower's own target band to match the app display.
    ``very_low``/``very_high`` mark the level-2 (severe) thresholds.
    """
    pts = _valid(readings)
    if not pts:
        return None
    weights = _weights(pts, max_gap_min)
    total = sum(weights)
    if total <= 0:
        return None

    minutes = {k: 0.0 for k in BAND_KEYS}
    for r, w in zip(pts, weights):
        v = r.value_mgdl
        if v < very_low:
            minutes["very_low"] += w
        elif v < low:
            minutes["low"] += w
        elif v <= high:
            minutes["in_range"] += w
        elif v <= very_high:
            minutes["high"] += w
        else:
            minutes["very_high"] += w

    pct = {k: minutes[k] / total * 100.0 for k in BAND_KEYS}
    return TimeInRanges(pct=pct, minutes=minutes, total_minutes=total, count=len(pts))


def time_in_tight_range_pct(
    readings: Sequence[GlucoseReading],
    low: float = TIGHT_LOW_MGDL,
    high: float = TIGHT_HIGH_MGDL,
    max_gap_min: float = DEFAULT_MAX_GAP_MIN,
) -> Optional[float]:
    """Time-weighted % of readings within the tight 70–140 mg/dL band."""
    pts = _valid(readings)
    if not pts:
        return None
    weights = _weights(pts, max_gap_min)
    total = sum(weights)
    if total <= 0:
        return None
    inside = sum(w for r, w in zip(pts, weights) if low <= r.value_mgdl <= high)
    return inside / total * 100.0


# --------------------------------------------------------------------------- #
# Ambulatory Glucose Profile (AGP)
# --------------------------------------------------------------------------- #

# Percentiles drawn in the AGP: outer 5–95 band, inner 25–75 (IQR) band, median.
AGP_PERCENTILES = (5, 25, 50, 75, 95)


@dataclass
class AGPBin:
    """Percentile summary of every reading whose time-of-day falls in one bin."""

    minute: float                 # centre of the bin, minutes past midnight
    count: int
    values: Dict[int, float]      # percentile (5/25/50/75/95) -> mg/dL

    @property
    def hour(self) -> float:
        return self.minute / 60.0


def compute_agp(
    readings: Sequence[GlucoseReading],
    bin_minutes: int = 30,
    percentiles: Sequence[int] = AGP_PERCENTILES,
    min_per_bin: int = 1,
) -> List[AGPBin]:
    """Collapse ``readings`` into time-of-day percentile bins for an AGP chart.

    Every reading is placed into a bin by its clock time (ignoring the date), so
    all days overlay into one 24-hour profile. Returns bins (ascending by time)
    that have at least ``min_per_bin`` readings; empty bins are omitted.
    """
    pts = _valid(readings)
    if not pts:
        return []

    n_bins = max(1, (24 * 60) // bin_minutes)
    buckets: List[List[float]] = [[] for _ in range(n_bins)]
    for r in pts:
        t = r.timestamp
        minute_of_day = t.hour * 60 + t.minute + t.second / 60.0
        idx = int(minute_of_day // bin_minutes)
        if idx >= n_bins:  # 23:59:59.x rounding guard
            idx = n_bins - 1
        buckets[idx].append(r.value_mgdl)

    out: List[AGPBin] = []
    for idx, vals in enumerate(buckets):
        if len(vals) < min_per_bin:
            continue
        vals.sort()
        out.append(
            AGPBin(
                minute=(idx + 0.5) * bin_minutes,
                count=len(vals),
                values={p: percentile(vals, p) for p in percentiles},
            )
        )
    return out


# --------------------------------------------------------------------------- #
# Event detection (hypo / hyper episodes)
# --------------------------------------------------------------------------- #

@dataclass
class GlucoseEvent:
    """A sustained excursion past a threshold."""

    kind: str                     # "low" or "high"
    start: datetime
    end: datetime
    extreme_mgdl: float           # nadir (low) or peak (high)

    @property
    def duration_min(self) -> float:
        return (self.end - self.start).total_seconds() / 60.0


def detect_events(
    readings: Sequence[GlucoseReading],
    threshold: float,
    kind: str,
    min_duration_min: float = 15.0,
    recovery_min: float = 15.0,
) -> List[GlucoseEvent]:
    """Find episodes past ``threshold`` lasting at least ``min_duration_min``.

    ``kind`` is ``"low"`` (readings below ``threshold``) or ``"high"`` (above).
    Following the consensus definition, an event stays open across brief dips
    back inside the range and only closes once the reading recovers for at least
    ``recovery_min``. Events shorter than ``min_duration_min`` are discarded.
    """
    pts = _valid(readings)
    if not pts:
        return []
    below = kind == "low"

    def triggered(v: float) -> bool:
        return v < threshold if below else v > threshold

    events: List[GlucoseEvent] = []
    start: Optional[datetime] = None
    last_trigger_t: Optional[datetime] = None
    extreme: Optional[float] = None

    def close() -> None:
        nonlocal start, last_trigger_t, extreme
        if start is not None and last_trigger_t is not None and extreme is not None:
            if (last_trigger_t - start).total_seconds() / 60.0 >= min_duration_min:
                events.append(GlucoseEvent(kind, start, last_trigger_t, extreme))
        start = last_trigger_t = extreme = None

    for r in pts:
        v = r.value_mgdl
        t = r.timestamp
        if triggered(v):
            if start is None:
                start = t
                extreme = v
            else:
                extreme = min(extreme, v) if below else max(extreme, v)
            last_trigger_t = t
        elif start is not None and last_trigger_t is not None:
            if (t - last_trigger_t).total_seconds() / 60.0 >= recovery_min:
                close()
    close()
    return events


# --------------------------------------------------------------------------- #
# Data coverage
# --------------------------------------------------------------------------- #

@dataclass
class Coverage:
    """How complete the recorded data is over its span."""

    first: datetime
    last: datetime
    count: int
    span_minutes: float
    covered_minutes: float
    days_with_data: int

    @property
    def active_pct(self) -> float:
        if self.span_minutes <= 0:
            return 0.0
        return min(100.0, self.covered_minutes / self.span_minutes * 100.0)

    @property
    def span_days(self) -> float:
        return self.span_minutes / 1440.0

    @property
    def sufficient(self) -> bool:
        """Consensus rule of thumb: >=14 days and >=70 % sensor-active time."""
        return self.span_days >= 14.0 and self.active_pct >= 70.0


def compute_coverage(
    readings: Sequence[GlucoseReading],
    max_gap_min: float = DEFAULT_MAX_GAP_MIN,
) -> Optional[Coverage]:
    """Span, sensor-active percentage, and distinct days covered by ``readings``."""
    pts = _valid(readings)
    if not pts:
        return None
    first = pts[0].timestamp
    last = pts[-1].timestamp
    span = (last - first).total_seconds() / 60.0
    covered = 0.0
    for i in range(len(pts) - 1):
        gap = (pts[i + 1].timestamp - pts[i].timestamp).total_seconds() / 60.0
        covered += min(max(0.0, gap), max_gap_min)
    days = len({r.timestamp.date() for r in pts})
    return Coverage(
        first=first,
        last=last,
        count=len(pts),
        span_minutes=span,
        covered_minutes=covered,
        days_with_data=days,
    )


def to_display(value_mgdl: Optional[float], is_mgdl: bool) -> Optional[float]:
    """Convert an mg/dL value to the caller's unit (mg/dL or mmol/L)."""
    if value_mgdl is None:
        return None
    return value_mgdl if is_mgdl else value_mgdl / MGDL_PER_MMOL
