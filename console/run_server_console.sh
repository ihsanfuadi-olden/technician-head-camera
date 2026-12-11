#!/bin/bash
# Open the console of a remote local server on this machine through an SSH tunnel.
# The remote backend listens on 127.0.0.1:$TH_WEB_PORT; the tunnel maps it to the same local port.
#   TH_CONSOLE_SERVER=user@host run_server_console.sh
# Optional: TH_CONSOLE_HOSTKEY (ssh HostKeyAlias), TH_WEB_PORT (default 8770).
HOST="${TH_CONSOLE_SERVER:?set TH_CONSOLE_SERVER=user@host}"
PORT="${TH_WEB_PORT:-8770}"
URL="http://127.0.0.1:$PORT"
LOG="$HOME/.cache/tech-head-server-console.log"
mkdir -p "$(dirname "$LOG")"
SSH_OPTS=(-o BatchMode=yes -o ExitOnForwardFailure=yes -o ConnectTimeout=8
          -o ServerAliveInterval=15 -o ServerAliveCountMax=3)
[ -n "$TH_CONSOLE_HOSTKEY" ] && SSH_OPTS+=(-o "HostKeyAlias=$TH_CONSOLE_HOSTKEY")

up() { curl -fs -m 3 "$URL/api/server" >/dev/null; }

if ! up; then
  # a tunnel left over from a suspended session can hold the port without answering
  pkill -f "^ssh .*-L 127.0.0.1:$PORT:127.0.0.1:$PORT" 2>/dev/null
  ssh -f -N "${SSH_OPTS[@]}" -L "127.0.0.1:$PORT:127.0.0.1:$PORT" "$HOST" >>"$LOG" 2>&1
  for _ in $(seq 1 20); do up && break; sleep 0.25; done
fi
if ! up; then
  notify-send "Tech Head Console" "Cannot reach the console on $HOST, see $LOG" 2>/dev/null
  exit 1
fi

for b in google-chrome chromium chromium-browser; do
  if command -v "$b" >/dev/null; then
    exec "$b" --app="$URL" --class=TechHeadConsole --user-data-dir="$HOME/.cache/tech-head-console-chrome" \
      --window-size=1500,950 >/dev/null 2>&1
  fi
done
exec xdg-open "$URL"
