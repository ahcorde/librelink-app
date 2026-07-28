#!/usr/bin/env python3
"""
Diagnostic tool for LibreLinkUp connection problems.

Runs the login -> connections -> graph flow step by step and prints the raw
server responses (with secrets redacted) so you can see exactly what is failing.

Usage:
    python diagnose.py                # prompts for credentials
    python diagnose.py you@mail.com   # prompts only for the password

Nothing sensitive (password, token) is printed. Share the output when reporting
an issue.
"""

from __future__ import annotations

import copy
import getpass
import json
import sys

from librelink.client import LibreLinkUpClient, LibreLinkUpError, REGIONS

REDACT_KEYS = {"token", "password", "authTicket", "email", "firstName", "lastName"}


def redact(obj):
    """Recursively blank out anything identifying or secret."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in REDACT_KEYS:
                out[k] = "***redacted***"
            else:
                out[k] = redact(v)
        return out
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


def show(title, payload):
    print(f"\n=== {title} ===")
    print(json.dumps(redact(copy.deepcopy(payload)), indent=2, default=str)[:4000])


def main() -> int:
    email = sys.argv[1] if len(sys.argv) > 1 else input("LibreLinkUp email: ").strip()
    password = getpass.getpass("Password: ")
    region = input(f"Region {REGIONS} [Auto]: ").strip() or "Auto"

    client = LibreLinkUpClient(email, password, region=region)

    # -- login (raw, so we can see redirects) ------------------------------- #
    print("\n>>> Logging in against", client._host)
    try:
        client.authenticate()
    except LibreLinkUpError as exc:
        print("\nLOGIN FAILED:", exc)
        if client.last_response:
            show("Last raw response", client.last_response)
        return 1

    print("Login OK.")
    print("  region in use :", client.region or "(default)")
    print("  token present :", bool(client.token))
    print("  user id known :", bool(client.user_id))
    print("  account-id set :", bool(client.account_id),
          "(sha256 of user id, sent as the Account-Id header)")
    print("  headers sent  :", {k: ("***" if k in ("Authorization",) else v)
                                 for k, v in client._headers().items()})

    # -- connections -------------------------------------------------------- #
    print("\n>>> GET /llu/connections")
    try:
        connections = client.get_connections()
    except LibreLinkUpError as exc:
        print("\nCONNECTIONS FAILED:", exc)
        show("Raw /llu/connections response", client.last_response or {})
        print("\nHTTP status code:", client.last_status_code)
        print(
            "\nHints:\n"
            "  - 'server status 4' / a 'step' message => open the official\n"
            "    LibreLinkUp mobile app and accept the latest terms of use.\n"
            "  - empty data with status 0 => this account is not following\n"
            "    anyone yet; add a connection in the app.\n"
            "  - HTTP 911 / non-JSON / Cloudflare => try again shortly, or the\n"
            "    'version' header in client.py may need bumping to a current\n"
            "    app release."
        )
        return 1

    show("Raw /llu/connections response", client.last_response or {})
    print(f"\nParsed {len(connections)} connection(s):")
    for c in connections:
        latest = c.latest.display_value if c.latest else "no reading"
        print(f"  - patientId={c.patient_id[:8]}…  latest={latest}")

    if not connections:
        print("\nNo connections found. This account is not following anyone.")
        return 0

    # -- graph -------------------------------------------------------------- #
    pid = connections[0].patient_id
    print(f"\n>>> GET /llu/connections/{pid[:8]}…/graph")
    try:
        latest, history = client.get_graph(pid)
    except LibreLinkUpError as exc:
        print("\nGRAPH FAILED:", exc)
        show("Raw graph response", client.last_response or {})
        return 1

    print("Graph OK.")
    print("  latest reading:", latest.display_value if latest else None,
          latest.unit_label if latest else "")
    print("  history points:", len(history))
    print("\nEverything works — the desktop app should load fine.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
