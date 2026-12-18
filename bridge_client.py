#!/usr/bin/env python3
"""Minimal client for local-approval pairing and authenticated bridge requests.

Keep the BridgeClient object (and its in-memory key) private to the authorized
agent process. It is deliberately not written to disk or printed.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlparse


def _request(url: str, method: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes, str]:
    req = urllib.request.Request(url, data=body or None, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as response:
            return response.status, response.read(), response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers.get("Content-Type", "")


class BridgeClient:
    def __init__(self, bridge_url: str, request_id: str, session_key: bytes):
        if len(session_key) != 32:
            raise ValueError("session key must contain exactly 32 bytes")
        self.base_url = bridge_url.rstrip("/")
        self.request_id = request_id
        self._key = session_key

    @classmethod
    def pair(cls, bridge_url: str, client_name: str = "Agent", wait: bool = True,
             timeout: int = 300) -> "BridgeClient":
        """Create an ephemeral key, ask Termux for approval, and optionally wait."""
        parsed_url = urlparse(bridge_url)
        if parsed_url.scheme != "https" and parsed_url.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("remote bridge URLs must use HTTPS")
        key = secrets.token_bytes(32)
        encoded = base64.urlsafe_b64encode(key).decode().rstrip("=")
        body = json.dumps({"client_name": client_name, "session_key": encoded}).encode()
        status, response, _ = _request(
            bridge_url.rstrip("/") + "/pair/request", "POST", body,
            {"Content-Type": "application/json"},
        )
        if status != 202:
            raise RuntimeError(f"Pair request failed ({status}): {response.decode(errors='replace')}")
        info = json.loads(response)
        print(f"Pairing request {info['request_id']} pending; session-key fingerprint: {info['fingerprint']}")
        client = cls(bridge_url, info["request_id"], key)
        if not wait:
            return client
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = client.request("GET", f"/pair/status/{client.request_id}")
            state = result.get("state")
            if state == "approved":
                return client
            if state != "pending":
                raise RuntimeError(f"Pairing is no longer pending: {state}")
            time.sleep(2)
        raise TimeoutError("Timed out waiting for local approval")

    def _authorization(self, method: str, path: str, body: bytes) -> str:
        timestamp = int(time.time())
        nonce = secrets.token_urlsafe(18)
        canonical = f"{method}\n{path}\n{hashlib.sha256(body).hexdigest()}\n{timestamp}\n{nonce}".encode()
        signature = hmac.new(self._key, canonical, hashlib.sha256).hexdigest()
        return f"BridgePair {self.request_id} {timestamp} {nonce} {signature}"

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        if not path.startswith("/"):
            raise ValueError("path must start with /")
        body = json.dumps(payload, separators=(",", ":")).encode() if payload is not None else b""
        auth_path = urlparse(path).path
        status, response, content_type = _request(
            self.base_url + path, method.upper(), body,
            {"Authorization": self._authorization(method.upper(), auth_path, body),
             "Content-Type": "application/json"},
        )
        if status >= 400:
            raise RuntimeError(f"Bridge request failed ({status}): {response.decode(errors='replace')}")
        if "application/json" in content_type:
            return json.loads(response)
        return response
