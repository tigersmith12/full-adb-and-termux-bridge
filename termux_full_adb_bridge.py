#!/usr/bin/env python3
"""Termux + ADB bridge with locally approved, temporary agent sessions.

WARNING: /termux/run and /termux/start execute arbitrary commands as the Termux
app user. /adb/run provides ADB control of the connected Android device. Approved
sessions have full command access; this service is not a sandbox and does not grant
root. Keep it loopback-only behind an HTTPS tunnel and stop it when finished.

Run in Termux after ADB is connected. Pairing requests require local approval via
bridge_pair.py; the optional legacy bearer mode is disabled unless explicitly enabled.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import os
import secrets
import signal
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

HOST = "127.0.0.1"
PORT = int(os.environ.get("ADB_BRIDGE_PORT", "8765"))
TOKEN_FILE = Path(os.environ.get("ADB_BRIDGE_TOKEN_FILE", str(Path.home() / ".adb_bridge_token"))).expanduser()
try:
    TOKEN = TOKEN_FILE.read_text(encoding="utf-8").strip()
except FileNotFoundError:
    TOKEN = ""
TOKEN = TOKEN or os.environ.get("ADB_BRIDGE_TOKEN", "")
LEGACY_TOKEN_ENABLED = os.environ.get("ADB_BRIDGE_ALLOW_LEGACY_TOKEN", "0") == "1"
MAX_BODY = 1_000_000
MAX_SYNC_SECONDS = 90
MAX_ADB_SECONDS = 120
MAX_OUTPUT_CHARS = 30_000
ADMIN_FILE = Path.home() / ".termux-agent-bridge" / "admin.key"
PAIRING_LOCK = threading.Lock()
PAIRINGS: dict[str, dict[str, Any]] = {}
NONCES: dict[str, set[str]] = {}
PAIR_REQUEST_TTL = 300
SESSION_TTL = 4 * 60 * 60
JOB_DIR = Path.home() / ".termux-agent-bridge" / "jobs"
MAX_JOB_LOG_BYTES = 256 * 1024
JOB_LOG_FLUSH_BYTES = 16 * 1024
MAX_ACTIVE_JOBS = 8
MAX_RETAINED_JOBS = 32
JOB_RETENTION_SECONDS = 24 * 60 * 60
JOBS: dict[str, dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()
AUDIT_FILE = Path.home() / ".termux-agent-bridge" / "audit.log"
MAX_AUDIT_BYTES = 1_000_000
AUDIT_BACKUPS = 5
AUDIT_LOCK = threading.Lock()


def audit_event(event: str, endpoint: str, session_id: str, status: str) -> None:
    """Append metadata-only audit records; never include command or result data."""
    timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    line = json.dumps({"time": timestamp, "event": event, "endpoint": endpoint,
                       "session": session_id, "status": status}, separators=(",", ":")) + "\n"
    encoded_size = len(line.encode("utf-8"))
    with AUDIT_LOCK:
        AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(AUDIT_FILE.parent, 0o700)
        try:
            current_size = AUDIT_FILE.stat().st_size
        except FileNotFoundError:
            current_size = 0
        if current_size + encoded_size > MAX_AUDIT_BYTES:
            oldest = AUDIT_FILE.with_name(f"{AUDIT_FILE.name}.{AUDIT_BACKUPS}")
            oldest.unlink(missing_ok=True)
            for index in range(AUDIT_BACKUPS - 1, 0, -1):
                source = AUDIT_FILE.with_name(f"{AUDIT_FILE.name}.{index}")
                if source.exists():
                    destination = AUDIT_FILE.with_name(f"{AUDIT_FILE.name}.{index + 1}")
                    os.replace(source, destination)
                    os.chmod(destination, 0o600)
            if AUDIT_FILE.exists():
                destination = AUDIT_FILE.with_name(f"{AUDIT_FILE.name}.1")
                os.replace(AUDIT_FILE, destination)
                os.chmod(destination, 0o600)
        descriptor = os.open(AUDIT_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        stream = os.fdopen(descriptor, "a", encoding="utf-8")
        try:
            os.fchmod(stream.fileno(), 0o600)
            with stream:
                stream.write(line)
        except Exception:
            stream.close()
            raise


def ensure_audit_log() -> None:
    """Create the private audit file before the launcher begins following it."""
    AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(AUDIT_FILE.parent, 0o700)
    descriptor = os.open(AUDIT_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)


def _persist_job_tail(log_path: Path, tail: bytearray, truncated: bool) -> None:
    marker = b"[older output omitted; showing the most recent output]\n" if truncated else b""
    payload = marker + bytes(tail[-(MAX_JOB_LOG_BYTES - len(marker)):])
    temporary = log_path.with_suffix(".tmp")
    temporary.write_bytes(payload)
    os.chmod(temporary, 0o600)
    os.replace(temporary, log_path)


def _stream_job_output(job_id: str, output_stream: Any, log_path: Path,
                       process: Any | None = None, audit_session_id: str | None = None) -> None:
    """Drain child output continuously while retaining only a bounded tail."""
    tail = bytearray()
    truncated = False
    since_flush = 0
    try:
        while True:
            chunk = output_stream.read(8192)
            if not chunk:
                break
            tail.extend(chunk)
            if len(tail) > MAX_JOB_LOG_BYTES:
                del tail[:-MAX_JOB_LOG_BYTES]
                truncated = True
            since_flush += len(chunk)
            if since_flush >= JOB_LOG_FLUSH_BYTES:
                try:
                    _persist_job_tail(log_path, tail, truncated)
                except OSError:
                    pass  # Keep draining the pipe even if the log volume is unavailable.
                since_flush = 0
    finally:
        try:
            output_stream.close()
        except OSError:
            pass
        try:
            _persist_job_tail(log_path, tail, truncated)
        except OSError:
            pass
        returncode = process.wait() if process is not None else None
        if process is not None and audit_session_id is not None:
            try:
                audit_event("result", "termux/start", audit_session_id,
                            f"job_returncode={returncode}")
            except OSError:
                print("AUDIT ERROR: long-job result could not be persisted", flush=True)
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job is not None:
                job["completed_at"] = time.time()
                output_done = job.get("output_done")
            else:
                output_done = None
        if output_done is not None:
            output_done.set()


def cleanup_jobs(now: float | None = None) -> None:
    """Expire completed jobs after a day and keep at most 32 completed jobs."""
    now = time.time() if now is None else now
    remove: list[str] = []
    with JOBS_LOCK:
        completed: list[tuple[float, str]] = []
        for job_id, job in JOBS.items():
            if job["process"].poll() is None:
                continue
            completed_at = job.get("completed_at")
            if completed_at is not None:
                if now - completed_at > JOB_RETENTION_SECONDS:
                    remove.append(job_id)
                else:
                    completed.append((completed_at, job_id))
        keep_count = max(0, MAX_RETAINED_JOBS - sum(
            job["process"].poll() is None for job in JOBS.values()
        ))
        completed.sort()
        if keep_count:
            remove.extend(job_id for _, job_id in completed[:-keep_count])
        else:
            remove.extend(job_id for _, job_id in completed)
        stale = {job_id: JOBS.pop(job_id) for job_id in set(remove) if job_id in JOBS}
    for job in stale.values():
        for key in ("log_path",):
            try:
                Path(job[key]).unlink(missing_ok=True)
                Path(job[key]).with_suffix(".tmp").unlink(missing_ok=True)
            except OSError:
                pass


def cleanup_stale_job_files() -> None:
    """Bound files left from previous bridge processes, which have no queryable IDs."""
    try:
        JOB_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(JOB_DIR, 0o700)
        for temporary in JOB_DIR.glob("*.tmp"):
            temporary.unlink(missing_ok=True)
        files = sorted(JOB_DIR.glob("*.log"), key=lambda path: path.stat().st_mtime, reverse=True)
    except OSError:
        return
    cutoff = time.time() - JOB_RETENTION_SECONDS
    for index, path in enumerate(files):
        try:
            if index >= MAX_RETAINED_JOBS or path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                continue
            if path.stat().st_size > MAX_JOB_LOG_BYTES:
                with path.open("rb") as source:
                    source.seek(-MAX_JOB_LOG_BYTES, os.SEEK_END)
                    tail = source.read(MAX_JOB_LOG_BYTES)
                marker = b"[older output omitted; showing the most recent output]\n"
                path.write_bytes(marker + tail[-(MAX_JOB_LOG_BYTES - len(marker)):])
                os.chmod(path, 0o600)
        except OSError:
            continue


def signed_authorization(request_id: str, key: bytes, method: str, path: str,
                        body: bytes = b"", timestamp: int | None = None,
                        nonce: str | None = None) -> str:
    """Build a proof-of-possession header for the temporary pairing key."""
    timestamp = int(time.time()) if timestamp is None else timestamp
    nonce = secrets.token_urlsafe(18) if nonce is None else nonce
    canonical = f"{method}\n{urlparse(path).path}\n{hashlib.sha256(body).hexdigest()}\n{timestamp}\n{nonce}".encode()
    signature = hmac.new(key, canonical, hashlib.sha256).hexdigest()
    return f"BridgePair {request_id} {timestamp} {nonce} {signature}"


def authorized_devices() -> list[str]:
    result = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=10)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "adb devices failed")
    found: list[str] = []
    for line in result.stdout.splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 2 and fields[1] == "device":
            found.append(fields[0])
    return found


def select_device(requested: Any = None) -> str:
    devices = authorized_devices()
    if requested:
        serial = str(requested)
        if serial not in devices:
            raise RuntimeError("requested serial is not an authorized connected device")
        return serial
    if len(devices) != 1:
        raise RuntimeError(f"expected exactly one authorized ADB device; found {len(devices)}")
    return devices[0]


def clipped(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + "\n...[output truncated]..."


def rotate_token_file() -> None:
    """Write a fresh token for the next launch; never print the token value."""
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = TOKEN_FILE.with_name(TOKEN_FILE.name + ".new")
    temporary.write_text(secrets.token_urlsafe(48) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, TOKEN_FILE)
    print(f"Rotated bearer token at {TOKEN_FILE}; the new value was not displayed.")


class Handler(BaseHTTPRequestHandler):
    server_version = "TermuxFullAdbBridge/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Suppress routine per-request access lines; the launcher keeps live output concise.
        return

    def _raw_body(self) -> bytes:
        if not hasattr(self, "_cached_body"):
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > MAX_BODY:
                raise ValueError("request body is too large")
            self._cached_body = self.rfile.read(length) if length else b""
        return self._cached_body

    def _auth(self) -> bool:
        header = self.headers.get("Authorization", "")
        if LEGACY_TOKEN_ENABLED and TOKEN and hmac.compare_digest(header, f"Bearer {TOKEN}"):
            self._audit_session_id = "legacy"
            return True
        try:
            scheme, request_id, timestamp, nonce, signature = header.split(" ", 4)
            if scheme != "BridgePair" or len(nonce) < 16 or len(nonce) > 100:
                raise ValueError
            stamp = int(timestamp)
            if abs(time.time() - stamp) > 60:
                raise ValueError
            body_hash = hashlib.sha256(self._raw_body()).hexdigest()
            canonical = f"{self.command}\n{urlparse(self.path).path}\n{body_hash}\n{timestamp}\n{nonce}".encode()
            with PAIRING_LOCK:
                item = PAIRINGS.get(request_id)
                if not item or item.get("state") != "approved" or item["expires"] < time.time():
                    raise ValueError
                key = item["key"]
                used = NONCES.setdefault(request_id, set())
                if nonce in used:
                    raise ValueError
                expected = hmac.new(key, canonical, hashlib.sha256).hexdigest()
                if not hmac.compare_digest(signature, expected):
                    raise ValueError
                if len(used) >= 4096:
                    raise ValueError
                used.add(nonce)
            self._audit_session_id = request_id
            return True
        except (ValueError, KeyError, TypeError):
            self._json(401, {"error": "unauthorized"})
            return False

    def _admin_auth(self) -> bool:
        try:
            expected = ADMIN_FILE.read_text(encoding="ascii").strip()
        except OSError:
            expected = ""
        supplied = self.headers.get("X-Bridge-Admin", "")
        if expected and hmac.compare_digest(supplied, expected):
            return True
        self._json(401, {"error": "local approval required"})
        return False

    def _json(self, code: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict[str, Any]:
        raw = self._raw_body()
        if not raw or len(raw) > MAX_BODY:
            raise ValueError("request body must be 1–1000000 bytes")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("JSON body must be an object")
        return value

    def _create_pairing(self, data: dict[str, Any]) -> None:
        name = data.get("client_name", "Agent")
        encoded_key = data.get("session_key")
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise ValueError("client_name must be 1–80 characters")
        if not isinstance(encoded_key, str) or len(encoded_key) > 100:
            raise ValueError("session_key must be base64url-encoded 32 random bytes")
        try:
            key = base64.b64decode(encoded_key + "=" * (-len(encoded_key) % 4), altchars=b"-_", validate=True)
        except Exception as exc:
            raise ValueError("invalid session_key") from exc
        if len(key) != 32:
            raise ValueError("session_key must decode to exactly 32 bytes")
        request_id = uuid.uuid4().hex
        fingerprint = hashlib.sha256(key).hexdigest()[:16]
        with PAIRING_LOCK:
            now = time.time()
            for stale, item in list(PAIRINGS.items()):
                if item.get("expires", 0) < now:
                    PAIRINGS.pop(stale, None)
                    NONCES.pop(stale, None)
            if sum(item.get("state") == "pending" for item in PAIRINGS.values()) >= 10:
                raise ValueError("too many pending pairing requests")
            if sum(item.get("state") == "approved" for item in PAIRINGS.values()) >= 10:
                raise ValueError("too many active pairing sessions")
            PAIRINGS[request_id] = {
                "name": name.strip(), "key": key, "fingerprint": fingerprint,
                "state": "pending", "created": now,
                "expires": now + PAIR_REQUEST_TTL,
            }
        self._json(202, {"request_id": request_id, "fingerprint": fingerprint,
                         "state": "pending", "expires_in": PAIR_REQUEST_TTL})

    def _pair_auth(self, request_id: str) -> bool:
        # Pair status can be polled while pending; regular endpoints require approval.
        header = self.headers.get("Authorization", "")
        try:
            scheme, supplied_id, timestamp, nonce, signature = header.split(" ", 4)
            if scheme != "BridgePair" or supplied_id != request_id or not 16 <= len(nonce) <= 100:
                raise ValueError
            if abs(time.time() - int(timestamp)) > 60:
                raise ValueError
            with PAIRING_LOCK:
                item = PAIRINGS.get(request_id)
                if not item or item["expires"] < time.time():
                    raise ValueError
                used = NONCES.setdefault(request_id, set())
                if nonce in used:
                    raise ValueError
                canonical = f"GET\n{urlparse(self.path).path}\n{hashlib.sha256(b'').hexdigest()}\n{timestamp}\n{nonce}".encode()
                expected = hmac.new(item["key"], canonical, hashlib.sha256).hexdigest()
                if not hmac.compare_digest(signature, expected) or len(used) >= 4096:
                    raise ValueError
                used.add(nonce)
            return True
        except (ValueError, KeyError, TypeError):
            self._json(401, {"error": "unauthorized"})
            return False

    def _audit_result(self, status: str) -> None:
        endpoint = getattr(self, "_audit_endpoint", None)
        if endpoint is None:
            return
        try:
            audit_event("result", endpoint, self._audit_session_id, status)
        except OSError:
            print("AUDIT ERROR: result record could not be persisted", flush=True)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/pair/pending":
            if not self._admin_auth():
                return
            with PAIRING_LOCK:
                now = time.time()
                for stale, item in list(PAIRINGS.items()):
                    if item["expires"] < now:
                        PAIRINGS.pop(stale, None)
                        NONCES.pop(stale, None)
                pending = [{"request_id": rid, "client_name": item["name"],
                            "fingerprint": item["fingerprint"],
                            "age_seconds": int(now - item["created"])}
                           for rid, item in PAIRINGS.items() if item["state"] == "pending"]
            self._json(200, {"pending": pending})
            return
        if path.startswith("/pair/status/"):
            request_id = path.rsplit("/", 1)[-1]
            if not self._pair_auth(request_id):
                return
            with PAIRING_LOCK:
                item = PAIRINGS.get(request_id)
                state = item["state"] if item else "expired"
            self._json(200, {"state": state})
            return
        if not self._auth():
            return
        try:
            if path == "/health":
                serials = authorized_devices()
                details = []
                for serial in serials:
                    def adb_text(*args: str) -> str:
                        r = subprocess.run(["adb", "-s", serial, *args], capture_output=True, text=True, timeout=10)
                        return r.stdout.strip()
                    details.append({
                        "serial": serial,
                        "model": adb_text("shell", "getprop", "ro.product.model"),
                        "android": adb_text("shell", "getprop", "ro.build.version.release"),
                    })
                self._json(200, {"ok": True, "termux_home": str(Path.home()), "devices": details})
                return

            if path == "/screenshot":
                serial = select_device()
                r = subprocess.run(["adb", "-s", serial, "exec-out", "screencap", "-p"],
                                   capture_output=True, timeout=20, check=True)
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(r.stdout)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(r.stdout)
                return

            if path.startswith("/termux/job/"):
                cleanup_jobs()
                job_id = path.rsplit("/", 1)[-1]
                with JOBS_LOCK:
                    job = JOBS.get(job_id)
                if not job:
                    self._json(404, {"error": "unknown job id"})
                    return
                proc = job["process"]
                rc = proc.poll()
                if rc is not None:
                    job["output_done"].wait(timeout=1)
                try:
                    log = Path(job["log_path"]).read_text(errors="replace")
                except OSError:
                    log = ""
                self._json(200, {"job_id": job_id, "running": rc is None,
                                 "returncode": rc, "output": clipped(log[-MAX_OUTPUT_CHARS:])})
                return

            self._json(404, {"error": "not found"})
        except Exception as exc:
            self._json(502, {"error": str(exc)[:500]})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/pair/request":
                self._create_pairing(self._body())
                return
            if path in {"/pair/approve", "/pair/revoke"}:
                if not self._admin_auth():
                    return
                data = self._body()
                request_id = data.get("request_id")
                with PAIRING_LOCK:
                    item = PAIRINGS.get(request_id) if isinstance(request_id, str) else None
                    if path == "/pair/approve":
                        if not item or item["state"] != "pending" or item["expires"] < time.time():
                            self._json(404, {"error": "pending request not found or expired"})
                            return
                        item["state"] = "approved"
                        item["expires"] = time.time() + SESSION_TTL
                        result = {"approved": True, "expires_in": SESSION_TTL}
                    else:
                        if not item or item["state"] != "approved":
                            self._json(404, {"error": "active session not found"})
                            return
                        item["state"] = "revoked"
                        item["expires"] = time.time()
                        result = {"revoked": True}
                self._json(200, {"request_id": request_id, **result})
                return
            if not self._auth():
                if path in {"/termux/run", "/termux/start", "/adb/run"}:
                    try:
                        audit_event("request", path.lstrip("/"), "unauthenticated", "http=401")
                    except OSError:
                        pass
                return
            if path in {"/termux/run", "/termux/start", "/adb/run"}:
                self._audit_endpoint = path.lstrip("/")
                try:
                    audit_event("request", self._audit_endpoint,
                                self._audit_session_id, "received")
                except OSError:
                    self._json(503, {"error": "audit log unavailable; execution was blocked"})
                    return
            data = self._body()
            if path == "/termux/run":
                command = data.get("command")
                cwd = data.get("cwd", str(Path.home()))
                if not isinstance(command, str) or not command.strip() or len(command) > 32_000:
                    raise ValueError("command must be a non-empty string up to 32000 characters")
                workdir = Path(str(cwd)).expanduser().resolve()
                if not workdir.is_dir():
                    raise ValueError("cwd is not a directory")
                r = subprocess.run(["bash", "-lc", command], cwd=str(workdir),
                                   capture_output=True, text=True, timeout=MAX_SYNC_SECONDS)
                self._audit_result(f"http=200,returncode={r.returncode}")
                self._json(200, {"returncode": r.returncode,
                                 "stdout": clipped(r.stdout), "stderr": clipped(r.stderr)})
                return

            if path == "/termux/start":
                command = data.get("command")
                cwd = data.get("cwd", str(Path.home()))
                if not isinstance(command, str) or not command.strip() or len(command) > 32_000:
                    raise ValueError("command must be a non-empty string up to 32000 characters")
                workdir = Path(str(cwd)).expanduser().resolve()
                if not workdir.is_dir():
                    raise ValueError("cwd is not a directory")
                JOB_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chmod(JOB_DIR, 0o700)
                cleanup_jobs()
                job_id = uuid.uuid4().hex[:16]
                log_path = JOB_DIR / f"{job_id}.log"
                with JOBS_LOCK:
                    active_jobs = sum(job["process"].poll() is None for job in JOBS.values())
                    if active_jobs >= MAX_ACTIVE_JOBS:
                        self._audit_result("http=429,job_limit")
                        self._json(429, {"error": f"too many active jobs (limit {MAX_ACTIVE_JOBS})"})
                        return
                    log_path.write_bytes(b"")
                    os.chmod(log_path, 0o600)
                    proc = subprocess.Popen(["bash", "-lc", command], cwd=str(workdir),
                                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                            start_new_session=True, bufsize=0)
                    JOBS[job_id] = {"process": proc, "log_path": str(log_path),
                                    "created_at": time.time(), "output_done": threading.Event(),
                                    "audit_session_id": self._audit_session_id}
                reader = threading.Thread(
                    target=_stream_job_output,
                    args=(job_id, proc.stdout, log_path, proc, self._audit_session_id), daemon=True
                )
                self._audit_result("http=202,accepted")
                reader.start()
                cleanup_jobs()
                self._json(202, {"job_id": job_id, "pid": proc.pid, "running": True})
                return

            if path == "/adb/run":
                args = data.get("args")
                if not isinstance(args, list) or not args or not all(isinstance(x, str) for x in args):
                    raise ValueError("args must be a non-empty array of strings, e.g. ['shell','getprop','ro.build.version.release']")
                serial = select_device(data.get("serial"))
                r = subprocess.run(["adb", "-s", serial, *args], capture_output=True,
                                   text=True, timeout=MAX_ADB_SECONDS)
                self._audit_result(f"http=200,returncode={r.returncode}")
                self._json(200, {"serial": serial, "returncode": r.returncode,
                                 "stdout": clipped(r.stdout), "stderr": clipped(r.stderr)})
                return

            self._json(404, {"error": "not found"})
        except subprocess.TimeoutExpired as exc:
            self._audit_result("http=504,timeout")
            self._json(504, {"error": f"command exceeded timeout ({exc.timeout}s)"})
        except (ValueError, json.JSONDecodeError) as exc:
            self._audit_result("http=400,rejected")
            self._json(400, {"error": str(exc)[:500]})
        except Exception as exc:
            self._audit_result("http=502,error")
            self._json(502, {"error": str(exc)[:500]})


def main() -> None:
    if not ADMIN_FILE.exists():
        ADMIN_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = ADMIN_FILE.with_suffix(".new")
        temporary.write_text(secrets.token_urlsafe(48) + "\n", encoding="ascii")
        os.chmod(temporary, 0o600)
        os.replace(temporary, ADMIN_FILE)
    cleanup_stale_job_files()
    ensure_audit_log()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"FULL-ACCESS bridge listening on http://{HOST}:{PORT}")
    print("POST /termux/run, POST /termux/start, GET /termux/job/<id>, POST /adb/run, GET /health, GET /screenshot")
    print("Access requires a locally approved pairing session.")
    if LEGACY_TOKEN_ENABLED and TOKEN:
        print("WARNING: legacy bearer-token access is enabled by configuration.")
    print(f"Approve pending pairings locally with: python {Path(__file__).with_name('bridge_pair.py')} approve")

    def graceful_stop(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, graceful_stop)
    signal.signal(signal.SIGTERM, graceful_stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Shutdown requested.")
    finally:
        server.server_close()
        if LEGACY_TOKEN_ENABLED and TOKEN:
            try:
                rotate_token_file()
            except Exception as exc:
                print(f"WARNING: token auto-rotation failed: {exc}")


if __name__ == "__main__":
    main()
