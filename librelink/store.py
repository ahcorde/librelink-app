"""Local glucose history store (CSV).

A tiny append-only CSV of readings, de-duplicated by ``(patient_id, sensor
timestamp)``. Both the CLI recorder (``record.py``) and the GUIs use this so a
long-range history (24h / 7d / 30d) builds up automatically while any of them
runs — the LibreLinkUp ``/graph`` endpoint itself only returns ~12h.

Nothing sensitive is stored: just glucose values, trends, and timestamps.
"""

from __future__ import annotations

import csv
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .client import Connection, GlucoseReading

# Shared history file used by the GUIs (the CLI recorder can point elsewhere).
DEFAULT_LOG_PATH = Path.home() / ".librelinkup_history.csv"

# CSV header. `recorded_at` is when *we* wrote the row; `reading_timestamp` is
# the sensor timestamp reported by the API (used for de-duplication).
FIELDNAMES = [
    "recorded_at",
    "patient_id",
    "patient_name",
    "reading_timestamp",
    "value_mgdl",
    "value",
    "unit",
    "trend",
    "trend_label",
    "color",
    "is_high",
    "is_low",
]

DedupKey = Tuple[str, str]


def reading_row(
    conn: Connection, reading: GlucoseReading, now: str
) -> Optional[Dict[str, object]]:
    """Build one CSV row, or None if the reading has no usable timestamp."""
    if reading.timestamp is None:
        return None
    return {
        "recorded_at": now,
        "patient_id": conn.patient_id,
        "patient_name": conn.full_name,
        "reading_timestamp": reading.timestamp.isoformat(),
        "value_mgdl": f"{reading.value_mgdl:.0f}",
        "value": f"{reading.value:g}",
        "unit": reading.unit_label,
        "trend": reading.trend,
        "trend_label": reading.trend_label,
        "color": reading.color,
        "is_high": int(reading.is_high),
        "is_low": int(reading.is_low),
    }


def load_keys(path: Path) -> Set[DedupKey]:
    """Read already-recorded ``(patient_id, reading_timestamp)`` pairs."""
    keys: Set[DedupKey] = set()
    if not path.exists():
        return keys
    try:
        with path.open(newline="") as fh:
            for row in csv.DictReader(fh):
                pid = row.get("patient_id") or ""
                ts = row.get("reading_timestamp") or ""
                if pid and ts:
                    keys.add((pid, ts))
    except OSError as exc:
        print(f"warning: could not read existing log {path}: {exc}", file=sys.stderr)
    return keys


def append_rows(path: Path, rows: Iterable[Dict[str, object]]) -> int:
    """Append rows, writing a header first if the file is new. Returns count."""
    rows = list(rows)
    if not rows:
        return 0
    write_header = not path.exists() or path.stat().st_size == 0
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=FIELDNAMES)
            if write_header:
                writer.writeheader()
            writer.writerows(rows)
    except OSError as exc:
        print(f"warning: could not write log {path}: {exc}", file=sys.stderr)
        return 0
    return len(rows)


def _row_to_reading(row: Dict[str, str]) -> Optional[GlucoseReading]:
    try:
        ts = datetime.fromisoformat(row["reading_timestamp"])
    except (KeyError, ValueError):
        return None
    try:
        value_mgdl = float(row.get("value_mgdl") or 0)
        value = float(row.get("value") or 0)
    except ValueError:
        return None
    return GlucoseReading(
        timestamp=ts,
        value_mgdl=value_mgdl,
        value=value,
        is_mgdl=(row.get("unit") == "mg/dL"),
        trend=int(row.get("trend") or 0),
        color=int(row.get("color") or 0),
        is_high=bool(int(row.get("is_high") or 0)),
        is_low=bool(int(row.get("is_low") or 0)),
    )


def read_history(
    path: Path,
    patient_id: Optional[str] = None,
    since: Optional[datetime] = None,
) -> List[GlucoseReading]:
    """Load stored readings (optionally for one patient / since a cutoff time),
    oldest -> newest."""
    if not path.exists():
        return []
    out: List[GlucoseReading] = []
    try:
        with path.open(newline="") as fh:
            for row in csv.DictReader(fh):
                if patient_id and row.get("patient_id") != patient_id:
                    continue
                reading = _row_to_reading(row)
                if reading is None or reading.timestamp is None:
                    continue
                if since is not None and reading.timestamp < since:
                    continue
                out.append(reading)
    except OSError as exc:
        print(f"warning: could not read history {path}: {exc}", file=sys.stderr)
        return []
    out.sort(key=lambda r: r.timestamp or datetime.min)
    return out


class HistoryStore:
    """Stateful de-duplicating writer/reader over a single CSV file."""

    def __init__(self, path: Path = DEFAULT_LOG_PATH) -> None:
        self.path = Path(path)
        self._keys: Set[DedupKey] = load_keys(self.path)

    def record_many(
        self, conn: Connection, readings: Iterable[GlucoseReading]
    ) -> int:
        """Append any not-yet-seen readings for ``conn``. Returns new-row count."""
        now = datetime.now().isoformat(timespec="seconds")
        rows: List[Dict[str, object]] = []
        for reading in readings:
            row = reading_row(conn, reading, now)
            if row is None:
                continue
            key: DedupKey = (row["patient_id"], row["reading_timestamp"])  # type: ignore[assignment]
            if key in self._keys:
                continue
            self._keys.add(key)
            rows.append(row)
        return append_rows(self.path, rows)

    def read(
        self, patient_id: Optional[str] = None, since: Optional[datetime] = None
    ) -> List[GlucoseReading]:
        return read_history(self.path, patient_id, since)
