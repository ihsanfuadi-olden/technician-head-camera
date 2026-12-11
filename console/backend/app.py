"""Tech Head Console backend: JSON API for the local server plus the built React app.

- Devices come from <TH_SERVER_DIR>/src/constants.py (UID_TO_HOSTNAME_MAPPINGS); addresses
  are resolved over mDNS (<hostname>.local).
- Recording, uploader and camera settings go through each device's fleet agent
  (http://<ip>:8080/api/...).
- The device RTSP stream (path "cam") is re-served as MJPEG for the browser.
- Recordings are read from the videos dir (TH_VIDEOS_DIR, server.conf VIDEOS_DIR,
  or ~/technical_head).
- "Add device" runs TH_SETUP_SCRIPT and streams its output.

See ../.env.example for all settings.
"""
import ast
import asyncio
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

HERE = Path(__file__).resolve().parent
SERVER_DIR = Path(os.environ.get("TH_SERVER_DIR", Path.home() / "thc-server")).expanduser().resolve()
CONSTANTS_PATH = SERVER_DIR / "src" / "constants.py"
SETUP_BATCH = Path(os.environ.get("TH_SETUP_SCRIPT", SERVER_DIR / "setup_domes_batch.sh")).expanduser()
FRONTEND_DIST = HERE.parent / "frontend" / "dist"

API_PORT = 8080
RTSP_PORT = 8554
# Alert files written by other services on a shared server, shown as banners.
ALERT_DIR = Path(os.environ.get("TH_ALERT_DIR", "/var/log/pfi-server"))
CABLE_SWAP_ALERT_FILE = ALERT_DIR / "cable_swap_alert.txt"
PHASE3_ALERT_FILE = ALERT_DIR / "phase3_alert.txt"
# Alert kinds to hide, comma separated (e.g. "cable_swap").
HIDDEN_ALERTS = {k.strip() for k in os.environ.get("TH_HIDE_ALERTS", "").split(",") if k.strip()}

IS_WINDOWS = os.name == "nt"
# Optional fixed addresses, one "uid=ip" per line, for hosts without mDNS.
DEVICE_IPS_FILE = SERVER_DIR / "device_ips.txt"

pool = ThreadPoolExecutor(max_workers=16)
app = FastAPI(title="Tech Head Console")


# ---------------------------------------------------------------- helpers
def videos_dir() -> Path:
    if os.environ.get("TH_VIDEOS_DIR"):
        return Path(os.environ["TH_VIDEOS_DIR"]).expanduser()
    conf = SERVER_DIR / "server.conf"
    if conf.exists():
        for line in conf.read_text().splitlines():
            if line.startswith("VIDEOS_DIR="):
                return Path(line.split("=", 1)[1].strip().strip('"'))
    return Path.home() / "technical_head"


def uid_mappings() -> dict:
    """UID_TO_HOSTNAME_MAPPINGS from constants.py, parsed without importing it."""
    try:
        tree = ast.parse(CONSTANTS_PATH.read_text())
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                getattr(t, "id", None) == "UID_TO_HOSTNAME_MAPPINGS" for t in node.targets
            ):
                value = ast.literal_eval(node.value)
                if isinstance(value, dict):
                    return {str(k): str(v) for k, v in value.items()}
    except (OSError, SyntaxError, ValueError):
        pass
    raw = videos_dir() / "raw"
    if raw.is_dir():
        return {d.name: d.name for d in sorted(raw.iterdir()) if d.is_dir() and any(d.iterdir())}
    return {}


_ip_cache: dict = {}


def _api_port_open(ip, timeout=1.5):
    try:
        with socket.create_connection((ip, API_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def fixed_ips() -> dict:
    out = {}
    try:
        for line in DEVICE_IPS_FILE.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if "=" in line:
                k, v = (x.strip() for x in line.split("=", 1))
                if k and v:
                    out[k] = v
    except OSError:
        pass
    return out


def resolve_ip(uid: str):
    """IPv4 of <hostname>.local, cached for 60 s (mDNS lookups are slow when offline).

    A device can announce several addresses; the first one whose fleet agent port
    answers wins."""
    host = uid_mappings().get(uid, uid)
    hit = _ip_cache.get(host)
    if hit and time.monotonic() - hit[1] < 60:
        return hit[0]
    # mDNS can briefly return only a stale address, so the last working one goes first.
    candidates = [_last_good[host]] if host in _last_good else []
    fixed = fixed_ips().get(uid) or fixed_ips().get(host)
    if fixed and fixed not in candidates:
        candidates.insert(0, fixed)
    old = socket.getdefaulttimeout()
    # Windows: also try the bare name (LLMNR/NetBIOS)
    names = [f"{host}.local", host] if IS_WINDOWS else [f"{host}.local"]
    try:
        socket.setdefaulttimeout(5)
        for name in names:
            try:
                for family, _, _, _, addr in socket.getaddrinfo(name, None):
                    if ipaddress.ip_address(addr[0]).version == 4 and addr[0] not in candidates:
                        candidates.append(addr[0])
            except OSError:
                continue
            if len(candidates) > (1 if fixed else 0):
                break
    finally:
        socket.setdefaulttimeout(old)
    ip = next((c for c in candidates if _api_port_open(c)), None)
    if ip:
        _last_good[host] = ip
        _ip_cache[host] = (ip, time.monotonic())
        return ip
    # nothing answers: return the best guess for display, uncached
    return _last_good.get(host) or (candidates[0] if candidates else None)


_last_good: dict = {}


def forget_ip(uid: str):
    _ip_cache.pop(uid_mappings().get(uid, uid), None)


def head_api(ip, path, payload=None, timeout=8):
    req = urllib.request.Request(
        f"http://{ip}:{API_PORT}{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
        method="POST" if payload is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None


def head_post(ip, path, payload, timeout=8):
    """POST to a head: (http status, json). Status 0 = no answer."""
    req = urllib.request.Request(
        f"http://{ip}:{API_PORT}{path}", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, None
    except Exception:
        return 0, None


def recording_state(ip):
    """RECORDING, STARTING, STOPPING, STOPPED, FAILED or OFFLINE."""
    if not ip:
        return "OFFLINE"
    data = head_api(ip, "/api/services/recording", timeout=6)
    if not data:
        return "OFFLINE"
    state = str(data.get("state", "")).lower()
    if state == "activating":
        return "STARTING"
    if state == "deactivating":
        return "STOPPING"
    if state == "failed":
        return "FAILED"
    if data.get("active"):
        return "RECORDING"
    if state == "inactive":
        return "STOPPED"
    return "OFFLINE"


def rtsp_ready(ip, timeout=3):
    try:
        with socket.create_connection((ip, RTSP_PORT), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(
                f"DESCRIBE rtsp://{ip}:{RTSP_PORT}/cam RTSP/1.0\r\nCSeq: 1\r\n"
                f"Accept: application/sdp\r\n\r\n".encode()
            )
            line = sock.recv(256).decode(errors="replace").split("\r\n", 1)[0]
        return " 200 " in f"{line} "
    except OSError:
        return False


async def run(fn, *args):
    return await asyncio.get_running_loop().run_in_executor(pool, fn, *args)


def need_ip(uid):
    if uid not in uid_mappings():
        raise HTTPException(404, f"unknown device {uid}")
    ip = resolve_ip(uid)
    if not ip:
        raise HTTPException(503, f"{uid} is offline (no {uid}.local)")
    return ip


def video_dirs(uid: str) -> list:
    """raw/<uid> holds uploaded 10 s segments, concatenated/<uid> the joined 1 min files."""
    return [videos_dir() / "raw" / uid, videos_dir() / "concatenated" / uid]


def video_files(uid: str) -> list:
    out = []
    for base in video_dirs(uid):
        if base.is_dir():
            out += [p for p in base.iterdir() if p.suffix.lower() == ".mp4" and p.is_file()]
    return out


def safe_video_path(uid: str, name: str) -> Path:
    for base in video_dirs(uid):
        base = base.resolve()
        path = (base / name).resolve()
        if path.parent == base and path.suffix.lower() == ".mp4" and path.is_file():
            return path
    raise HTTPException(404, "video not found")


# ---------------------------------------------------------------- server
@app.get("/api/server")
def server_info():
    vdir = videos_dir()
    try:
        if hasattr(os, "statvfs"):
            st = os.statvfs(vdir if vdir.exists() else Path.home())
            total = st.f_blocks * st.f_frsize
            used = total - st.f_bfree * st.f_frsize
            avail = st.f_bavail * st.f_frsize
        else:  # Windows
            du = shutil.disk_usage(vdir if vdir.exists() else Path.home())
            total, used, avail = du.total, du.used, du.free
        disk = {
            "used_gb": round(used / 1024**3, 1),
            "total_gb": round(total / 1024**3, 1),
            "percent": round(used / max(used + avail, 1) * 100),
        }
    except OSError:
        disk = None
    alerts = []
    if CABLE_SWAP_ALERT_FILE.exists():
        alerts.append({"kind": "cable_swap", "text": CABLE_SWAP_ALERT_FILE.read_text(errors="replace").strip()[:500]})
    if PHASE3_ALERT_FILE.exists():
        alerts.append({"kind": "phase3", "text": PHASE3_ALERT_FILE.read_text(errors="replace").strip()[:500]})
    return {
        "hostname": socket.gethostname(),
        "server_dir": str(SERVER_DIR),
        "videos_dir": str(vdir),
        "disk": disk,
        "alerts": [a for a in alerts if a["kind"] not in HIDDEN_ALERTS],
        "time": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
    }


def open_folder_target(uid: str | None):
    """Folder to open and entry to select: concatenated/ with the device's folder selected."""
    joined = videos_dir() / "concatenated"
    if joined.is_dir():
        dev = joined / uid if uid and uid in uid_mappings() else None
        return joined, dev if dev is not None and dev.is_dir() else None
    return videos_dir(), None


@app.post("/api/server/open-videos")
async def open_videos(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    uid = body.get("uid") if isinstance(body, dict) else None
    if not uid:
        # older clients send no uid; fall back to the only device if there is one
        uids = list(uid_mappings())
        if len(uids) == 1:
            uid = uids[0]
    target, newest = open_folder_target(uid)
    target.mkdir(parents=True, exist_ok=True)
    quiet = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if IS_WINDOWS:
        if newest is not None:
            subprocess.Popen(["explorer", f"/select,{newest}"], **quiet)
        else:
            os.startfile(str(target))
        return {"opened": str(target), "selected": newest.name if newest else None}
    if newest is not None and shutil.which("nautilus"):
        subprocess.Popen(["nautilus", "--select", str(newest)], **quiet)
    else:
        subprocess.Popen(["xdg-open", str(target)], **quiet)
    return {"opened": str(target), "selected": newest.name if newest else None}


# ---------------------------------------------------------------- devices
def device_summary(uid):
    ip = resolve_ip(uid)
    rec = recording_state(ip)
    if rec == "OFFLINE":
        forget_ip(uid)  # re-resolve next poll, the address may have changed
    status = head_api(ip, "/api/status", timeout=6) if ip and rec != "OFFLINE" else None
    return {"uid": uid, "ip": ip, "recording": rec, "status": status, "checked": time.time()}


@app.get("/api/devices")
async def devices():
    uids = list(uid_mappings())
    results = await asyncio.gather(*(run(device_summary, u) for u in uids))
    return {"devices": results}


@app.get("/api/devices/{uid}")
async def device(uid: str):
    if uid not in uid_mappings():
        raise HTTPException(404, f"unknown device {uid}")
    return await run(device_summary, uid)


@app.get("/api/devices/{uid}/recording")
async def device_recording(uid: str):
    if uid not in uid_mappings():
        raise HTTPException(404, f"unknown device {uid}")
    return {"uid": uid, "recording": await run(lambda: recording_state(resolve_ip(uid)))}


@app.post("/api/devices/{uid}/recording")
async def set_device_recording(uid: str, request: Request):
    action = (await request.json()).get("action")
    if action not in ("start", "stop"):
        raise HTTPException(400, "action must be start or stop")
    ip = need_ip(uid)
    code, _ = await run(head_post, ip, "/api/services/recording", {"action": action}, 20)
    if code == 409:
        raise HTTPException(409, f"{uid} is still busy with the previous start/stop, try again in a few seconds")
    if code != 200:
        raise HTTPException(502, f"{uid} did not accept {action}")
    return {"uid": uid, "recording": await run(recording_state, ip)}


@app.post("/api/recording/all")
async def set_all_recording(request: Request):
    action = (await request.json()).get("action")
    if action not in ("start", "stop"):
        raise HTTPException(400, "action must be start or stop")

    def one(uid):
        ip = resolve_ip(uid)
        ok = bool(ip) and head_post(ip, "/api/services/recording", {"action": action}, 20)[0] == 200
        return {"uid": uid, "ok": ok, "recording": recording_state(ip)}

    return {"results": await asyncio.gather(*(run(one, u) for u in uid_mappings()))}


@app.post("/api/devices/{uid}/uploader")
async def set_uploader(uid: str, request: Request):
    action = (await request.json()).get("action")
    if action not in ("start", "stop"):
        raise HTTPException(400, "action must be start or stop")
    res = await run(head_api, need_ip(uid), "/api/services/uploader", {"action": action})
    if res is None:
        raise HTTPException(502, "uploader change failed")
    return res


@app.get("/api/devices/{uid}/camera")
async def camera(uid: str):
    res = await run(head_api, need_ip(uid), "/api/camera")
    if not res:
        raise HTTPException(502, "camera settings unavailable")
    return res


@app.post("/api/devices/{uid}/camera")
async def save_camera(uid: str, request: Request):
    values = (await request.json()).get("values") or {}
    ip = need_ip(uid)
    errors = {}
    for key, value in values.items():
        res = await run(head_api, ip, f"/api/camera/{key}", {"value": int(value)})
        if res is None or res.get("error"):
            errors[key] = (res or {}).get("error", "no response")
    if errors:
        return JSONResponse({"ok": False, "errors": errors}, status_code=502)
    return {"ok": True}


# ---------------------------------------------------------------- stream
# One live-view decoder per device: a new viewer stops the previous ffmpeg, since a stalled
# client never reads again and its disconnect is never seen.
LIVE_PROCS = {}
LIVE_STALL_S = 10
LIVE_SENT = {}  # uid -> monotonic time of the last chunk read by the viewer


async def stop_live(uid):
    old = LIVE_PROCS.pop(uid, None)
    if old is not None and old.returncode is None:
        old.kill()
        await old.wait()


@app.get("/api/devices/{uid}/stream.mjpg")
async def stream(uid: str, request: Request, height: int = 720):
    ip = need_ip(uid)
    if not shutil.which("ffmpeg"):
        raise HTTPException(500, "ffmpeg not installed")
    deadline = time.monotonic() + 30  # the camera needs ~10-15 s after a start
    while not await run(rtsp_ready, ip):
        if time.monotonic() > deadline or await request.is_disconnected():
            raise HTTPException(504, "stream not published (is the device recording?)")
        await asyncio.sleep(1.5)
    filters = [f"scale=-2:{max(240, min(height, 1080))}"]
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-loglevel", "error", "-rtsp_transport", "tcp",
        # Drop corrupt packets and frames with missing references (lost on Wi-Fi) so the
        # view holds the last good frame instead of showing smeared ones.
        "-fflags", "nobuffer+discardcorrupt", "-flags", "low_delay-output_corrupt",
        "-i", f"rtsp://{ip}:{RTSP_PORT}/cam",
        "-vf", ",".join(filters), "-q:v", "5", "-f", "mpjpeg", "-boundary_tag", "frame", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    await stop_live(uid)
    LIVE_PROCS[uid] = proc
    sent = {"t": time.monotonic()}

    async def watchdog():
        # A client can stop reading without closing the connection; stop the stream after
        # LIVE_STALL_S of no reads so the page can reconnect.
        while proc.returncode is None:
            await asyncio.sleep(2)
            if time.monotonic() - sent["t"] > LIVE_STALL_S:
                if proc.returncode is None:
                    proc.kill()
                if LIVE_PROCS.get(uid) is proc:
                    LIVE_PROCS.pop(uid, None)
                # Killing ffmpeg alone leaves the response blocked on unsent data, which holds
                # one of the browser's per-host connections. Abort the transport as well.
                transport = request.scope.get("thc.transport")
                if transport is not None and not transport.is_closing():
                    transport.abort()
                return

    guard = asyncio.create_task(watchdog())

    async def body():
        try:
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk or await request.is_disconnected():
                    break
                yield chunk
                sent["t"] = LIVE_SENT[uid] = time.monotonic()
        finally:
            guard.cancel()
            if LIVE_PROCS.get(uid) is proc:
                LIVE_PROCS.pop(uid, None)
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    return StreamingResponse(body(), media_type="multipart/x-mixed-replace; boundary=frame")


@app.get("/api/devices/{uid}/stream-health")
def stream_health(uid: str):
    """Seconds since the live viewer last read a frame (None when no stream is running)."""
    proc = LIVE_PROCS.get(uid)
    t = LIVE_SENT.get(uid)
    running = proc is not None and proc.returncode is None
    return {"running": running, "idle_s": round(time.monotonic() - t, 1) if (running and t) else None}


# ---------------------------------------------------------------- videos
@app.get("/api/devices/{uid}/videos")
def list_videos(uid: str, limit: int = 60):
    # List the joined 1 min files; fall back to raw 10 s segments when nothing is joined yet.
    joined_dir = videos_dir() / "concatenated" / uid
    files = [p for p in video_files(uid) if p.parent == joined_dir]
    dirs = [joined_dir]
    if not files:
        files, dirs = video_files(uid), video_dirs(uid)
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    total = sum(p.stat().st_size for p in files)
    return {
        "dir": " + ".join(str(d) for d in dirs if d.is_dir()) or str(dirs[0]),
        "count": len(files),
        "total_gb": round(total / 1024**3, 2),
        "videos": [
            {
                "name": p.name,
                "size_mb": round(p.stat().st_size / 1024**2, 1),
                "mtime": p.stat().st_mtime,
                "kind": "concat" if p.parent.parent.name == "concatenated" else "raw",
            }
            for p in files[: max(1, min(limit, 500))]
        ],
    }


_frame_cache: dict = {}


@app.get("/api/devices/{uid}/last-frame")
def last_frame_info(uid: str):
    """Newest recording on this server, used as the still shown while live view is off."""
    files = video_files(uid)
    if not files:
        return {"name": None}
    newest = max(files, key=lambda p: p.stat().st_mtime)
    return {"name": newest.name, "mtime": newest.stat().st_mtime}


@app.get("/api/devices/{uid}/last-frame.jpg")
def last_frame(uid: str, name: str):
    """One JPEG from near the end of a recording, cached per file."""
    path = safe_video_path(uid, name)
    key = str(path)
    if key not in _frame_cache:
        filters = ["scale=-2:720"]
        res = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-sseof", "-1.5", "-i", str(path), "-frames:v", "1",
             "-vf", ",".join(filters), "-q:v", "4", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
            capture_output=True, timeout=20,
        )
        if res.returncode != 0 or not res.stdout:
            raise HTTPException(500, "could not read a frame from the recording")
        if len(_frame_cache) > 32:
            _frame_cache.clear()
        _frame_cache[key] = res.stdout
    return Response(_frame_cache[key], media_type="image/jpeg", headers={"Cache-Control": "max-age=60"})


# ---------------------------------------------------------------- event history
# Written by head-telemetry and head-alert: <videos>/telemetry/<uid>/<uid>_events_YYYYmmdd.jsonl
@app.get("/api/devices/{uid}/events")
def device_events(uid: str, day: str | None = None):
    if uid not in uid_mappings():
        raise HTTPException(404, f"unknown device {uid}")
    folder = videos_dir() / "telemetry" / uid
    prefix = f"{uid}_events_"
    days = sorted(
        (p.name[len(prefix):-len(".jsonl")] for p in folder.glob(f"{prefix}*.jsonl")),
        reverse=True,
    ) if folder.is_dir() else []
    day = day or time.strftime("%Y%m%d")
    if not (day.isdigit() and len(day) == 8):
        raise HTTPException(400, "day must be YYYYmmdd")
    events, files, short_files = [], 0, 0
    path = folder / f"{prefix}{day}.jsonl"
    if path.is_file():
        for line in path.read_text(errors="replace").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "segment":
                files += 1
                exp, got = ev.get("expected_frames"), ev.get("frames")
                if not (isinstance(exp, int) and isinstance(got, int) and got < exp):
                    continue  # complete segments are only counted
                short_files += 1
            events.append(ev)
    events.sort(key=lambda e: e.get("epoch") or 0, reverse=True)
    return {"day": day, "days": days, "events": events[:500], "files": files, "short_files": short_files}


@app.get("/api/devices/{uid}/videos/{name}")
def get_video(uid: str, name: str):
    return FileResponse(safe_video_path(uid, name), media_type="video/mp4")


# ---------------------------------------------------------------- add devices
@app.post("/api/devices/add")
async def add_devices(request: Request):
    uids = [u.strip() for u in (await request.json()).get("uids", []) if str(u).strip()]
    if not uids:
        raise HTTPException(400, "no UIDs given")
    if not all(u.replace("-", "").replace("_", "").isalnum() for u in uids):
        raise HTTPException(400, "UIDs may only contain letters, digits, - and _")
    if IS_WINDOWS or not SETUP_BATCH.is_file():
        # no setup script: only add the devices to this console's list
        mappings = uid_mappings()
        mappings.update({u: u for u in uids})
        write_constants(mappings, f"add-{'-'.join(uids)}")
        _ip_cache.clear()

        async def body_local():
            yield f"Added to this console's list: {', '.join(uids)}\n".encode()
            yield b"Device setup (uploads, clock) is not done from this computer.\n"
            yield b"\n__EXIT__ 0\n"
        return StreamingResponse(body_local(), media_type="text/plain")
    proc = await asyncio.create_subprocess_exec(
        "bash", str(SETUP_BATCH), *uids, cwd=str(SERVER_DIR),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )

    async def body():
        yield f"Setting up {len(uids)} device(s)...\n".encode()
        async for line in proc.stdout:
            yield line
        code = await proc.wait()
        _ip_cache.clear()
        yield f"\n__EXIT__ {code}\n".encode()

    return StreamingResponse(body(), media_type="text/plain")


def write_constants(mappings: dict, why: str) -> Path:
    """Rewrite constants.py with these devices; a dated backup of the old file is kept next to it."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = CONSTANTS_PATH.with_name(f"constants.py.bak-{stamp}-{why}")
    CONSTANTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    if CONSTANTS_PATH.exists():
        backup.write_text(CONSTANTS_PATH.read_text())
    quote3 = "'" * 3
    lines = [quote3, "Generated by the Tech Head Console", quote3, "", "UID_TO_HOSTNAME_MAPPINGS = {"]
    lines += [f'    "{k}": "{v}",' for k, v in mappings.items()]
    lines += ["}", ""]
    tmp = CONSTANTS_PATH.with_name("constants.py.tmp")
    tmp.write_text("\n".join(lines))
    os.replace(tmp, CONSTANTS_PATH)
    return backup


# ---------------------------------------------------------------- remove a device
@app.post("/api/devices/{uid}/remove")
async def remove_device(uid: str):
    """Remove a device from the console list only; its recordings and the device are untouched."""
    mappings = uid_mappings()
    if uid not in mappings:
        raise HTTPException(404, f"{uid} is not in the device list")
    keep = {k: v for k, v in mappings.items() if k != uid}
    backup = write_constants(keep, f"remove-{uid}")
    _ip_cache.pop(mappings[uid], None)
    _ip_cache.pop(uid, None)
    await stop_live(uid)
    return {"ok": True, "removed": uid, "backup": backup.name, "devices": list(keep)}


# ---------------------------------------------------------------- frontend
if FRONTEND_DIST.is_dir():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    @app.get("/{path:path}")
    def spa(path: str):
        target = (FRONTEND_DIST / path).resolve()
        if path and target.is_file() and FRONTEND_DIST.resolve() in target.parents:
            return FileResponse(target)
        return FileResponse(FRONTEND_DIST / "index.html", headers={"Cache-Control": "no-cache"})


# --------------------------------------------------------------- transport
def _capture_transport(inner):
    """Expose uvicorn's transport in the request scope so the live view watchdog can abort it."""
    async def wrapper(scope, receive, send):
        if scope.get("type") == "http":
            transport = getattr(getattr(send, "__self__", None), "transport", None)
            if transport is not None:
                scope["thc.transport"] = transport
        await inner(scope, receive, send)
    wrapper.fastapi = inner
    return wrapper


api = app
app = _capture_transport(api)
