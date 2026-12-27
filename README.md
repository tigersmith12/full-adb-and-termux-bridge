# Termux + ADB Agent Bridge

A small Python HTTP service that runs inside Termux and lets an explicitly authorized agent work in Termux and control a paired Android device through ADB. It binds to loopback; an outbound HTTPS tunnel can make it reachable without exposing an ADB port.

## License

This project is source-available under MITNC-1.0; it is **not OSI-approved open source**. The license applies only to original project content for which the copyright holder has licensing rights. Third-party software and dependencies retain their own licenses and notices; they are not relicensed here. See [`LICENSE`](LICENSE).

## Capabilities

- `GET /health` — reports Termux home and authorized ADB device model/Android version.
- `GET /screenshot` — returns a PNG capture of the device display.
- `POST /termux/run` — runs a shell command as the Termux app user; synchronous, up to 90 seconds.
- `POST /termux/start` — starts a longer-running Termux command and returns a job ID.
- `GET /termux/job/<id>` — polls a started command and returns its output/status.
- `POST /adb/run` — executes an ADB client command against the single connected device (or a specified authorized serial), including `adb shell` operations.

See [`skill.md`](skill.md) for agent operating instructions.

## Termux setup

1. Install Termux and enable Android **Developer options → Wireless debugging**.
2. In Termux, install the tools and pair/connect ADB to the phone:

   ```sh
   pkg install python android-tools
   adb pair <pairing-address>:<pairing-port>
   adb connect <device-address>:<connection-port>
   adb devices -l
   ```

   Pairing and connection use different ports. Do not enable legacy ADB TCP port 5555 for internet access.
3. Put `termux_full_adb_bridge.py`, `bridge_pair.py`, and `start_bridge.sh` together in Termux home. Keep `bridge_client.py` available to the agent-side client. Start both services with:

   ```sh
   chmod +x ~/start_bridge.sh
   ~/start_bridge.sh
   ```

   The launcher prints the tunnel URL (not a credential) and shows a compact, source-labeled live view: bridge startup/errors, metadata-only audit events, and summarized tunnel connection/warning/error events. Routine HTTP access lines are suppressed. Raw tunnel diagnostics remain in `~/.termux-agent-bridge/logs/cloudflared.log`; the audit trail is separately stored at `~/.termux-agent-bridge/audit.log`, with mode 0600 and rotation at 1 MB (five backups). Audit entries contain timestamp, endpoint, session identifier, and HTTP/return status only—never commands, arguments, outputs, or HMAC/session secrets. Long-job output remains separately stored in the bounded private `jobs/` directory so `/termux/job/<id>` can return it; it is never copied into the audit trail. Run `~/start_bridge.sh --verbose` for unfiltered bridge/tunnel output. It does not print a bearer key. It explicitly forces legacy bearer authentication off and clears any inherited `ADB_BRIDGE_TOKEN`; pairing is the launcher-supported auth flow. On first run, the bridge creates a private local admin key at `~/.termux-agent-bridge/admin.key` for the approval CLI.

4. Pairing replaces the need to copy a bearer token. The agent creates an ephemeral 32-byte HMAC session key and sends it to the pairing endpoint over HTTPS. On Termux, review the client name and key fingerprint and approve only the request you expect:

   ```sh
   python ~/bridge_pair.py list
   python ~/bridge_pair.py approve
   ```

   Requests expire after five minutes. Approval is local, sessions expire after four hours or when the bridge stops, and each API request is HMAC-signed with a fresh nonce to prevent replay. Revoke an active session with `python ~/bridge_pair.py revoke <request_id>`. The session key is kept in memory by the agent and bridge, and is never printed by either. The optional `bridge_client.py` module implements the client-side pairing and signing protocol.

   Keep the bridge and tunnel running only while pairing or using the approved session. To request a separate Termux session labeled **ADB / Termux Bridge**, run `~/start_bridge.sh --new-session`. Termux must allow external run commands. In `~/.termux/termux.properties`, enable `allow-external-apps = true` and run `termux-reload-settings`; Android may also prompt for permission. If that mechanism is unavailable, open a new Termux session and run the launcher normally.

## API examples

The agent-side client creates a fresh session key and waits for your local approval. Keep the `BridgeClient` object private; its key is held only in memory.

```python
from bridge_client import BridgeClient

bridge = BridgeClient.pair("https://your-current-tunnel.trycloudflare.com", "Authorized agent")
print(bridge.request("GET", "/health"))
print(bridge.request("POST", "/termux/run", {"command": "pwd && git status --short"}))
```

For long builds, call `/termux/start` and poll `/termux/job/<job_id>` instead of holding an HTTP request open. The bridge allows at most eight concurrent jobs. Each job retains only its latest 256 KiB of output; on the next job start or poll, completed logs older than 24 hours are removed and the retained-job set is capped at 32. Orphaned logs from earlier bridge runs are pruned at startup. The launcher always disables legacy bearer mode; do not enable it for routine use.

## Security model

**This is remote command execution, not a sandbox.** An approved session grants arbitrary command execution as Termux and ADB control of the connected Android device. ADB does not grant root, but it can install apps, inspect device state, capture the screen, and operate the UI. Termux can access files permitted to the Termux app; ADB shell may access additional shared device surfaces. Use a dedicated development device/profile with test accounts and data whenever possible.

- Keep the service bound to `127.0.0.1`; do not expose ports `5037` or `5555` directly.
- Pair only when you are ready to grant access, and approve only a request you initiated. Pairing keys are short-lived and never printed; session keys live only in process memory.
- Legacy bearer support remains in the bridge only for manual compatibility testing, but `start_bridge.sh` explicitly disables it and unsets inherited bearer-token environment values. The launcher flow uses local pairing only.
- Long-job stdout/stderr is kept temporarily in the private `~/.termux-agent-bridge/jobs` directory (bounded to 256 KiB per job and pruned under the retention policy above). Avoid commands that print credentials or private data.
- Stop both bridge and tunnel when not actively working. Stopping only the tunnel does not stop the bridge or invalidate active sessions; stop the bridge to revoke all in-memory pairings.
- Do not run destructive commands, access personal data, or interact with sensitive apps unless the device owner explicitly asks.

## Development status

The full bridge's ADB endpoint and screenshot endpoint were exercised against a stock Android 17 device. A Termux session was opened and a new session created using the Termux keyboard shortcut. Graceful SIGTERM token-file rotation was tested locally with a temporary file, and the new token was not logged. The long-running `/termux/start` job workflow is implemented but should be tested before relying on it for lengthy builds.
