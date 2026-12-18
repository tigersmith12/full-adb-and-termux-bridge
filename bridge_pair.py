#!/usr/bin/env python3
"""Locally review, approve, and revoke temporary agent pairing sessions."""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE = f"http://127.0.0.1:{os.environ.get('ADB_BRIDGE_PORT', '8765')}"
ADMIN_FILE = Path.home() / ".termux-agent-bridge" / "admin.key"


def request(path: str, method: str = "GET", payload: dict | None = None) -> dict:
    try:
        admin_key = ADMIN_FILE.read_text(encoding="ascii").strip()
    except OSError as exc:
        raise SystemExit("Bridge admin key is missing; start the bridge first.") from exc
    body = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=body, method=method,
        headers={"X-Bridge-Admin": admin_key, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return json.loads(response.read())
    except (urllib.error.URLError, TimeoutError) as exc:
        raise SystemExit(f"Cannot reach the local bridge at {BASE}: {exc}") from exc


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in {"approve", "list", "revoke"}:
        raise SystemExit("Usage: python bridge_pair.py [list|approve|revoke REQUEST_ID]")
    if sys.argv[1] == "revoke":
        if len(sys.argv) != 3:
            raise SystemExit("Usage: python bridge_pair.py revoke REQUEST_ID")
        request("/pair/revoke", "POST", {"request_id": sys.argv[2]})
        print("Pairing session revoked.")
        return
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python bridge_pair.py [list|approve]")

    pending = request("/pair/pending").get("pending", [])
    if not pending:
        print("No pairing requests waiting for approval.")
        return
    for item in pending:
        safe_name = "".join(char if char.isprintable() and char not in "\r\n\t" else "?"
                            for char in item["client_name"])
        print(f"\nRequest: {item['request_id']}\nClient: {safe_name}\n"
              f"Key fingerprint: {item['fingerprint']}\nWaiting: {item['age_seconds']} seconds")
        if sys.argv[1] == "list":
            continue
        answer = input("Approve this temporary session? [y/N] ").strip().lower()
        if answer == "y":
            result = request("/pair/approve", "POST", {"request_id": item["request_id"]})
            print(f"Approved for up to {result['expires_in'] // 3600} hours.")
        else:
            print("Not approved; request will expire automatically.")


if __name__ == "__main__":
    main()
