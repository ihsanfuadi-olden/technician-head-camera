#!/bin/bash
# Start the console backend if it is not running, then open it as an app window.
#   run_web_gui.sh            start and open a window
#   run_web_gui.sh --server   run the backend in the foreground only
# Settings are read from console.env next to this script (see .env.example).
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
if [ -f "$HERE/console.env" ]; then set -a; . "$HERE/console.env"; set +a; fi
PORT="${TH_WEB_PORT:-8770}"
URL="http://127.0.0.1:$PORT"
PY="${TH_PYTHON:-$HOME/.venvs/th-web/bin/python}"
LOG="${TH_LOG:-$HOME/.cache/tech-head-console.log}"
mkdir -p "$(dirname "$LOG")"

up() { curl -fs -m 2 "$URL/api/server" >/dev/null; }

if [ "$1" = "--server" ]; then
  cd "$HERE/backend" && exec "$PY" -m uvicorn app:app --host 127.0.0.1 --port "$PORT"
fi

if ! up; then
  (cd "$HERE/backend" && nohup "$PY" -m uvicorn app:app --host 127.0.0.1 --port "$PORT" >"$LOG" 2>&1 &)
  for _ in $(seq 1 40); do up && break; sleep 0.25; done
fi
if ! up; then
  notify-send "Tech Head Console" "Backend did not start, see $LOG" 2>/dev/null
  exit 1
fi

for b in google-chrome chromium chromium-browser; do
  if command -v "$b" >/dev/null; then
    exec "$b" --app="$URL" --class=TechHeadConsole --user-data-dir="$HOME/.cache/tech-head-console-chrome" \
      --window-size=1500,950 >/dev/null 2>&1
  fi
done
# Without Chrome, use a WebKitGTK window so the console still opens as an app, not a tab.
if /usr/bin/python3 -c "import gi; gi.require_version('WebKit2', '4.1')" 2>/dev/null; then
  exec /usr/bin/python3 "$HERE/console_window.py" "$URL" >>"$LOG" 2>&1
fi
if command -v firefox >/dev/null; then
  exec firefox --new-window "$URL" >/dev/null 2>&1
fi
exec xdg-open "$URL"
