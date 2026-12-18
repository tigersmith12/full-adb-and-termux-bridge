#!/data/data/com.termux/files/usr/bin/bash
# Start the localhost bridge and its Cloudflare Quick Tunnel in one labeled session.
set -Eeuo pipefail

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
BRIDGE="$SCRIPT_DIR/termux_full_adb_bridge.py"
PORT="${ADB_BRIDGE_PORT:-8765}"
TOKEN_FILE="${ADB_BRIDGE_TOKEN_FILE:-$HOME/.adb_bridge_token}"
RUN_DIR="$HOME/.termux-agent-bridge"
LOG_DIR="$RUN_DIR/logs"
SESSION_TITLE='ADB / Termux Bridge'

if [[ "${1:-}" == "--new-session" ]]; then
  # Termux's RUN_COMMAND service opens a separate terminal session. It must be
  # enabled in Termux settings and the app must grant RUN_COMMAND permission.
  if ! command -v am >/dev/null 2>&1; then
    echo "This option must be run from Termux (Android's 'am' command is missing)." >&2
    exit 1
  fi
  am startservice --user 0 \
    -n com.termux/.app.RunCommandService \
    -a com.termux.RUN_COMMAND \
    --es com.termux.RUN_COMMAND_PATH "$SCRIPT_DIR/start_bridge.sh" \
    --es com.termux.RUN_COMMAND_WORKDIR "$SCRIPT_DIR" \
    --esa com.termux.RUN_COMMAND_ARGUMENTS --foreground \
    --ez com.termux.RUN_COMMAND_BACKGROUND false
  echo "Requested a new Termux session. If Android denies it, enable Termux: RUN_COMMAND and allow external apps."
  exit
fi

VERBOSE=0
for arg in "$@"; do
  case "$arg" in
    --foreground) ;;
    --verbose) VERBOSE=1 ;;
    *) echo "Usage: ./start_bridge.sh [--new-session] [--verbose]" >&2; exit 2 ;;
  esac
done

if [[ ! -f "$BRIDGE" ]]; then
  echo "Bridge script not found: $BRIDGE" >&2
  exit 1
fi
command -v python >/dev/null || { echo "Install Python in Termux: pkg install python" >&2; exit 1; }
command -v cloudflared >/dev/null || { echo "Install cloudflared and make sure it is on PATH." >&2; exit 1; }

mkdir -p "$LOG_DIR"
chmod 700 "$RUN_DIR" "$LOG_DIR"
export ADB_BRIDGE_TOKEN_FILE="$TOKEN_FILE"
# Pairing is the only supported launcher auth mode. Do not inherit an opt-in
# legacy bearer setting from an old shell profile or launcher environment.
export ADB_BRIDGE_ALLOW_LEGACY_TOKEN=0
unset ADB_BRIDGE_TOKEN

# OSC title updates the active Termux tab/session label.
printf '\033]0;%s\007' "$SESSION_TITLE"
echo "Starting $SESSION_TITLE ..."
echo "Logs: $LOG_DIR"

python "$BRIDGE" >"$LOG_DIR/bridge.log" 2>&1 &
BRIDGE_PID=$!
cloudflared tunnel --no-autoupdate --url "http://127.0.0.1:$PORT" >"$LOG_DIR/cloudflared.log" 2>&1 &
TUNNEL_PID=$!

cleanup() {
  trap - INT TERM EXIT
  echo
  echo "Stopping bridge and tunnel ..."
  kill "$TUNNEL_PID" "$BRIDGE_PID" 2>/dev/null || true
  wait "$TUNNEL_PID" 2>/dev/null || true
  wait "$BRIDGE_PID" 2>/dev/null || true
  echo "Stopped. Active pairing sessions are now invalidated."
}
trap cleanup INT TERM EXIT

# Wait for cloudflared to publish its temporary HTTPS URL.
TUNNEL_URL=''
for ((i=0; i<90; i++)); do
  if ! kill -0 "$TUNNEL_PID" 2>/dev/null; then
    echo "cloudflared exited early. See $LOG_DIR/cloudflared.log" >&2
    exit 1
  fi
  TUNNEL_URL="$(grep -Eo 'https://[[:alnum:]-]+\.trycloudflare\.com' "$LOG_DIR/cloudflared.log" | head -n 1 || true)"
  [[ -n "$TUNNEL_URL" ]] && break
  sleep 1
done
if [[ -z "$TUNNEL_URL" ]]; then
  echo "Timed out waiting for the tunnel URL. Check $LOG_DIR/cloudflared.log" >&2
  exit 1
fi

printf '\n=== Bridge access ===\nHTTPS link: %s\n' "$TUNNEL_URL"
printf 'Pair from your agent, then approve locally with: python %s approve\n' "$SCRIPT_DIR/bridge_pair.py"
# Summarize a connection if it registered already; otherwise the live view catches it.
CONNECTION_LINE="$(grep 'Registered tunnel connection' "$LOG_DIR/cloudflared.log" | tail -n 1 || true)"

printf '\n=== Live logs (Ctrl+C stops both processes) ===\n'
if ((VERBOSE)); then
  echo "Verbose mode: showing recent raw logs and new lines."
  tail -n 50 -F "$LOG_DIR/bridge.log" "$LOG_DIR/cloudflared.log" "$RUN_DIR/audit.log"
else
  echo "Compact view; audit metadata: $RUN_DIR/audit.log; raw tunnel diagnostics: $LOG_DIR/cloudflared.log (use --verbose for recent raw logs)."
  echo "[bridge] Starting local service at http://127.0.0.1:$PORT"
  if [[ -n "$CONNECTION_LINE" ]]; then
    PROTOCOL="$(sed -n 's/.*protocol=\([^ ]*\).*/\1/p' <<<"$CONNECTION_LINE")"
    LOCATION="$(sed -n 's/.*location=\([^ ]*\).*/\1/p' <<<"$CONNECTION_LINE")"
    echo "[tunnel] Connected${PROTOCOL:+ via $PROTOCOL}${LOCATION:+ ($LOCATION)}."
  else
    echo "[tunnel] URL published; waiting for connection status."
  fi
  tail -n 0 -F "$LOG_DIR/bridge.log" "$LOG_DIR/cloudflared.log" "$RUN_DIR/audit.log" |
    awk '
      /^==> .* <==$/ {
        source = index($0, "bridge.log") ? "bridge" : (index($0, "audit.log") ? "audit" : "tunnel")
        next
      }
      {
        if (source == "audit") {
          print "[audit] " $0
          fflush()
        } else if (source == "bridge" && $0 ~ /listening|Access requires|WARNING|ERROR|Shutdown|Rotated/) {
          print "[bridge] " $0
          fflush()
        } else if (source == "tunnel" && $0 ~ /ping_group_range/) {
          if (!icmp_note) print "[tunnel] ICMP ping helper unavailable (non-fatal for the HTTP tunnel)."
          icmp_note = 1
          fflush()
        } else if (source == "tunnel" && $0 ~ /Registered tunnel connection/) {
          protocol = location = ""
          if (match($0, /protocol=[^ ]+/)) protocol = substr($0, RSTART + 9, RLENGTH - 9)
          if (match($0, /location=[^ ]+/)) location = substr($0, RSTART + 9, RLENGTH - 9)
          print "[tunnel] Connected" (protocol ? " via " protocol : "") (location ? " (" location ")" : "") "."
          fflush()
        } else if (source == "tunnel" && $0 ~ /ERR/) {
          sub(/^.* ERR /, "", $0)
          print "[tunnel] ERROR: " $0
          fflush()
        } else if (source == "tunnel" && $0 ~ /WRN/) {
          sub(/^.* WRN /, "", $0)
          print "[tunnel] Warning: " $0
          fflush()
        }
      }
    '
fi
