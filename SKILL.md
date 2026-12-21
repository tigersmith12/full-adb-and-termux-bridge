---
name: termux-adb-agent-bridge
description: Use an explicitly authorized Termux HTTP bridge to build projects in Termux and operate a paired Android device through ADB.
---

# Termux + ADB Bridge Skill

## Purpose

Use this bridge only when the device owner explicitly enables it and authorizes the requested work. It supports project setup/builds in Termux and ADB-based Android testing without a custom Arena MCP connector.

## Connection

The bridge is a localhost-only Python service inside Termux, normally at port `8765`, reached through an HTTPS tunnel. The recommended flow uses a temporary HMAC session key created by the agent. Termux displays the client name and key fingerprint; the device owner approves locally with `bridge_pair.py`. The agent signs every API request; the bridge rejects unapproved, expired, and replayed requests. Pairings are memory-only, expire after four hours, and are revoked when the bridge stops. Never print or persist the session key.

Legacy bearer auth is disabled by default. It can be explicitly enabled with `ADB_BRIDGE_ALLOW_LEGACY_TOKEN=1` for migration; a configured legacy token grants full remote command execution and should be kept secret. Graceful shutdown rotates its file only in that opt-in mode.

The bridge exposes:

- `GET /health`
- `GET /screenshot`
- `POST /termux/run` with `{ "command": "...", "cwd": "..." }`
- `POST /termux/start` with the same shape for long-running work
- `GET /termux/job/<job_id>` to poll a started command
- `POST /adb/run` with `{ "args": ["shell", "..."], "serial": "optional" }`

## Operating procedure

1. Confirm the user has enabled the bridge for this task and that the current tunnel is live. Do not reuse a stale URL or session key.
2. Pair by calling `/pair/request` through the included client, then ask the user to review and approve the displayed request locally. Do not ask for their local admin key.
3. Call `/health` first. If there is not exactly one authorized device, stop and ask which device to target; never guess a serial.
4. Use `/termux/run` for short diagnostics, package installs, Git operations, and project edits. Use `/termux/start` plus job polling for builds or other long tasks.
5. Work in a clearly named project directory under Termux home (for example, `~/projects/<project>`). Keep generated artifacts and logs out of shared storage unless the user asks otherwise.
6. Use `/adb/run` only for the device task at hand. Prefer explicit `adb -s <serial>` selection when more than one device is attached.
7. Use `/screenshot` only when needed to orient UI automation or verify a requested UI action. Do not inspect unrelated notifications, galleries, files, or apps.
8. Before destructive changes (deleting files, clearing app data, uninstalling, resetting settings, publishing, or sending messages), explain the exact action and obtain confirmation.
9. Report what was changed, what was tested, and any remaining limitations. Do not claim a build or screenshot was saved unless the result was actually verified.

## Security boundaries

This is full Termux-user command execution plus ADB control—not a sandbox and not root. Commands can read/write anything available to the Termux process; ADB can operate across the device UI and may have access to shared storage. Do not use a personal daily-driver phone for broad autonomous work if it contains sensitive data. Prefer a dedicated test device/profile with synthetic accounts/data.

Never expose ADB ports `5037` or `5555` to the public internet. Use the authenticated HTTPS tunnel and approve sessions locally. Revoke an active session with the local pairing CLI, or stop the bridge to invalidate all sessions. If a session key or tunnel credential appears in chat or logs, revoke it before continuing.

## Project/repo hygiene

- Keep session keys, admin keys, tunnel URLs, local IPs, device serials, screenshots, and personal filesystem paths out of Git.
- Use environment variables or a local ignored token file; add `.env`, token files, logs, screenshots, build outputs, and `__pycache__/` to `.gitignore`.
- Prefer a README with setup, endpoints, threat model, and tested status. Include no real credentials in examples.
