#!/usr/bin/env python3
"""
Record LibreLinkUp glucose readings to a CSV file.

Pulls the latest reading (and, on request, the recent history graph) for every
person the account follows and appends them to a CSV log. Rows are de-duplicated
by ``(patient_id, reading_timestamp)`` so it is safe to run repeatedly or on a
loop without creating duplicates.

Usage:
    python record.py                     # one snapshot -> glucose_log.csv
    python record.py -o me.csv           # choose the output file
    python record.py --history           # also backfill the recent graph history
    python record.py --watch             # keep recording every minute
    python record.py --watch --interval 300   # ...every 5 minutes

Credentials are reused from the desktop app's saved config
(``~/.librelinkup_desktop.json``) when present; otherwise you are prompted.
Nothing sensitive is written to the CSV.
"""

from __future__ import annotations

import argparse
import getpass
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Set

from librelink.client import (
    Connection,
    GlucoseReading,
    LibreLinkUpClient,
    LibreLinkUpError,
    REGIONS,
)
from librelink.config import load_credentials, save_credentials
from librelink.store import (
    DedupKey,
    append_rows as _append_rows,
    load_keys as _load_existing_keys,
    reading_row as _row,
)


def _gather_rows(
    client: LibreLinkUpClient,
    connections: List[Connection],
    include_history: bool,
    now: str,
) -> List[Dict[str, object]]:
    """Build CSV rows for every connection's latest reading (+ history)."""
    rows: List[Dict[str, object]] = []
    for conn in connections:
        readings: List[GlucoseReading] = []
        if include_history:
            latest, history = client.get_graph(conn.patient_id)
            readings.extend(history)
            if latest is not None:
                readings.append(latest)
        elif conn.latest is not None:
            readings.append(conn.latest)

        # De-dup within this batch too (history + latest often overlap).
        seen_in_batch: Set[str] = set()
        for reading in readings:
            row = _row(conn, reading, now)
            if row is None:
                continue
            ts = row["reading_timestamp"]
            if ts in seen_in_batch:
                continue
            seen_in_batch.add(ts)  # type: ignore[arg-type]
            rows.append(row)
    return rows


def record_once(
    client: LibreLinkUpClient,
    path: Path,
    include_history: bool,
    existing: Set[DedupKey],
) -> int:
    """Fetch, de-dup, and append. Returns the number of new rows written."""
    connections = client.get_connections()
    if not connections:
        print("No followed connections on this account — nothing to record.")
        return 0

    now = datetime.now().isoformat(timespec="seconds")
    candidate_rows = _gather_rows(client, connections, include_history, now)

    new_rows: List[Dict[str, object]] = []
    for row in candidate_rows:
        key: DedupKey = (row["patient_id"], row["reading_timestamp"])  # type: ignore[assignment]
        if key in existing:
            continue
        existing.add(key)
        new_rows.append(row)

    _append_rows(path, new_rows)

    stamp = datetime.now().strftime("%H:%M:%S")
    if new_rows:
        names = sorted({str(r["patient_name"]) for r in new_rows})
        print(f"[{stamp}] +{len(new_rows)} reading(s) for {', '.join(names)} -> {path}")
    else:
        print(f"[{stamp}] no new readings")
    return len(new_rows)


def _make_client(region_hint: Optional[str]) -> LibreLinkUpClient:
    creds = load_credentials()
    email = creds.get("email", "")
    password = creds.get("password", "")
    region = region_hint or creds.get("region", "Auto")

    if not email:
        email = input("LibreLinkUp email: ").strip()
    if not password:
        password = getpass.getpass("Password: ")
    if region_hint is None and not creds.get("region"):
        region = input(f"Region {REGIONS} [Auto]: ").strip() or "Auto"

    client = LibreLinkUpClient(email, password, region=region)
    client.authenticate()
    # Persist email/region (not the password) so subsequent runs need less input.
    save_credentials(email, client.region or "Auto")
    return client


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Record LibreLinkUp glucose readings to a CSV file.",
    )
    parser.add_argument(
        "-o", "--output", default="glucose_log.csv", type=Path,
        help="CSV file to append to (default: glucose_log.csv)",
    )
    parser.add_argument(
        "--history", action="store_true",
        help="also record the recent history graph, not just the latest reading",
    )
    parser.add_argument(
        "--watch", action="store_true",
        help="keep recording on an interval instead of taking a single snapshot",
    )
    parser.add_argument(
        "--interval", type=int, default=60,
        help="seconds between samples when --watch is set (default: 60)",
    )
    parser.add_argument(
        "--region", default=None,
        help="force a data region (e.g. eu, us); default reuses saved/Auto",
    )
    args = parser.parse_args(argv)

    try:
        client = _make_client(args.region)
    except LibreLinkUpError as exc:
        print(f"Sign-in failed: {exc}", file=sys.stderr)
        return 1

    path: Path = args.output
    existing = _load_existing_keys(path)
    if existing:
        print(f"Loaded {len(existing)} existing reading(s) from {path}")

    try:
        # First pass backfills history when asked; the watch loop only needs the
        # latest reading each minute.
        record_once(client, path, args.history, existing)
        if not args.watch:
            return 0

        print(f"Recording every {args.interval}s — press Ctrl-C to stop.")
        while True:
            time.sleep(args.interval)
            try:
                record_once(client, path, include_history=False, existing=existing)
            except LibreLinkUpError as exc:
                # Transient (rate limit, expired session, network) — log and retry.
                print(f"warning: {exc}", file=sys.stderr)
    except KeyboardInterrupt:
        print("\nStopped.")
    except LibreLinkUpError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
