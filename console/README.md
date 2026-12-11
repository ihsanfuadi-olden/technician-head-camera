# Tech Head Console

Web console for the local server: device list and status, start/stop recording, live view,
device health, camera settings, recordings, event history, and adding or removing devices.

- `backend/`: FastAPI app (`app.py`). Talks to each device's fleet agent on port 8080 and
  re-serves its RTSP stream (port 8554) as MJPEG. Serves the built frontend.
- `frontend/`: React + TypeScript, built with Vite.
- `run_web_gui.sh`: starts the backend if needed and opens the console as an app window.
- `console_window.py`: WebKitGTK window used when Chrome is not installed.
- `run_server_console.sh`: opens a remote server's console through an SSH tunnel.

## Requirements

- Python 3.10+ for the backend
- `ffmpeg` (live view and recording thumbnails)
- Node.js 20+ to build the frontend
- Optional, for the app window without Chrome: `python3-gi gir1.2-webkit2-4.1`

## Install

```bash
python3 -m venv ~/.venvs/th-web
~/.venvs/th-web/bin/pip install -r backend/requirements.txt

cd frontend
npm ci
npm run build          # output: frontend/dist, served by the backend
cd ..

cp .env.example console.env   # then edit TH_SERVER_DIR and the port
```

## Run

```bash
./run_web_gui.sh            # start the backend and open the window
./run_web_gui.sh --server   # backend only, in the foreground
```

The backend binds to 127.0.0.1 only. Open `http://127.0.0.1:$TH_WEB_PORT` in a browser.

Development: run the backend with `--server`, then `npm run dev` in `frontend/`. Vite proxies
`/api` to the backend on `TH_WEB_PORT`.

## systemd (user service)

`server/systemd/user/tech-head-console-web.service` runs the backend from
`~/tech-head-console/backend` with `~/tech-head-console/console.env`:

```bash
cp server/systemd/user/tech-head-console-web.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now tech-head-console-web
loginctl enable-linger "$USER"   # keep it running without a login session
```

The unit sets `DISPLAY` and the session bus so "Open folder" can open a file manager window.

## Configuration

All settings are environment variables, read from `console.env`. See `.env.example`.

| Variable | Default | Purpose |
|---|---|---|
| `TH_WEB_PORT` | `8770` | Backend port |
| `TH_SERVER_DIR` | `~/thc-server` | Folder with `src/constants.py`, `server.conf`, `device_ips.txt` |
| `TH_VIDEOS_DIR` | `VIDEOS_DIR` in `server.conf`, else `~/technical_head` | Recordings root |
| `TH_SETUP_SCRIPT` | `$TH_SERVER_DIR/setup_domes_batch.sh` | Optional script run by "Add device" (see below) |
| `TH_ALERT_DIR` | `/var/log/pfi-server` | Alert files shown as banners |
| `TH_HIDE_ALERTS` | empty | Alert kinds to hide, comma separated |
| `TH_PYTHON`, `TH_LOG` | venv python, `~/.cache/tech-head-console.log` | `run_web_gui.sh` only |
| `TH_CONSOLE_DEVTOOLS` | off | WebKit inspector in `console_window.py` |
| `TH_CONSOLE_SERVER`, `TH_CONSOLE_HOSTKEY` | none | `run_server_console.sh` only |

The device list is `UID_TO_HOSTNAME_MAPPINGS` in `$TH_SERVER_DIR/src/constants.py`. Devices are
found over mDNS as `<hostname>.local`; add `uid=ip` lines to `device_ips.txt` where mDNS is not
available.

## App window

Without Chrome, `run_web_gui.sh` opens `console_window.py`, a plain GTK window with the same
console. Keys: F11 full screen, Ctrl+R or F5 reload, Ctrl+= / Ctrl+- / Ctrl+0 zoom. Downloads
are saved to the user's Downloads folder.

## Adding a device

"Add device" registers the device UID in the console list
(`$TH_SERVER_DIR/src/constants.py`). It does not set up the Pi: install the
firmware with `firmware/deploy.sh` first (see `firmware/README.md`). If
`TH_SETUP_SCRIPT` points to an existing script, the console runs it with the
new UIDs; no such script ships with this repository.
