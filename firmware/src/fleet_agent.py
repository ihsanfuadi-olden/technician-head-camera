"""Fleet agent: HTTP API (status, settings, recording control, setup, OTA) and LAN beacon for the console."""

import hashlib
import json
import logging
import getpass
import os
import re
import shutil
import socket
import subprocess
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path, PurePosixPath

log = logging.getLogger("fleet-agent")

PORT = int(os.environ.get("FLEET_AGENT_PORT", "8080"))
BEACON_PORT = int(os.environ.get("FLEET_BEACON_PORT", "45454"))
BEACON_INTERVAL = float(os.environ.get("FLEET_BEACON_INTERVAL", "10"))
BASE_DIR = Path(__file__).resolve().parent.parent
VERSION_FILE = BASE_DIR / "version.txt"
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", Path.home()))
VIDEO_DEVICE = "/dev/video0"
RECORD_SERVICE = "video-record.service"
SSH_DIR = Path.home() / ".ssh"
KEY_NAME = "id_ed25519"
LEGACY_KEY_NAME = "id_rsa"
DEVICE_USER = getpass.getuser()
BACKLOG_DIR_PATH = Path("/var/lib/technical-head/backlog")
UNSYNC_DIR_PATH = Path("/var/lib/technical-head/unsync")

# OTA update. apply_update.sh (run as root by dome-ota.service) does the work and owns rollback.
OTA_DIR = Path(os.environ.get("FLEET_OTA_DIR", "/var/lib/technical-head/ota"))
OTA_UNIT = "dome-ota.service"
# Transient unit: no unit file to install. Exact args are whitelisted in deploy.sh's sudoers.
OTA_START_CMD = [
    "sudo", "/usr/bin/systemd-run", "--unit=dome-ota", "--collect", "--no-block",
    str(BASE_DIR / "src/setup/apply_update.sh"),
]
OTA_MAX_BYTES = 50 * 1024 * 1024
OTA_MAX_UNPACKED_BYTES = 200 * 1024 * 1024
OTA_START_GRACE_SECONDS = 30
OTA_REQUIRED_FILES = [
    "deploy.sh",
    "version.txt",
    "src/fleet_agent.py",
    "src/health_agent.py",
    "src/setup/apply_update.sh",
    "services/fleet-agent.service",
    "services/health-agent.service",
]


def run(cmd, env=None, check=True):
    try:
        return subprocess.run(cmd, env={**os.environ, **(env or {})}, check=check, capture_output=True, text=True)
    except subprocess.CalledProcessError as e:
        log.error(
            "command failed (rc=%s): %s | stdout=%r | stderr=%r",
            e.returncode, " ".join(map(str, cmd)), (e.stdout or "").strip(), (e.stderr or "").strip(),
        )
        raise


def error_text(e):
    return (getattr(e, "stderr", None) or str(e)).strip()


_caches = []


def ttl_cache(ttl):
    """Cache a zero-argument function's result for `ttl` seconds (slow subprocess/disk lookups)."""

    def decorator(fn):
        state = {"at": None, "value": None}

        def wrapper():
            now = time.monotonic()
            if state["at"] is None or now - state["at"] >= ttl:
                state["value"] = fn()
                state["at"] = now
            return state["value"]

        wrapper.clear = lambda: state.update(at=None, value=None)
        wrapper.__wrapped__ = fn
        _caches.append(wrapper)
        return wrapper

    return decorator


def clear_caches():
    for cached in _caches:
        cached.clear()


def get_device_uid():
    uid = os.environ.get("DEVICE_UUID")
    if uid:
        return uid
    return subprocess.check_output(["hostname"]).decode().strip()


def ping_server(host):
    result = run(["ping", "-c", "1", "-W", "5", host], check=False)
    return result.returncode == 0


def update_env(endpoint_dir, endpoint_server):
    run(["sudo", str(BASE_DIR / "src/setup/update_env.sh"), endpoint_dir, endpoint_server])


def regenerate_ssh_key(device_uid):
    key_path = SSH_DIR / KEY_NAME
    tmp_path = SSH_DIR / f"{KEY_NAME}.new"
    tmp_pub_path = SSH_DIR / f"{KEY_NAME}.new.pub"
    SSH_DIR.mkdir(mode=0o700, exist_ok=True)
    comment = f"{DEVICE_USER}@{device_uid}"
    tmp_path.unlink(missing_ok=True)
    tmp_pub_path.unlink(missing_ok=True)
    run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path), "-C", comment])
    tmp_pub_path.rename(key_path.with_suffix(".pub"))
    tmp_path.rename(key_path)
    (SSH_DIR / LEGACY_KEY_NAME).unlink(missing_ok=True)
    (SSH_DIR / f"{LEGACY_KEY_NAME}.pub").unlink(missing_ok=True)


def update_known_hosts(endpoint_server):
    run(["ssh-keygen", "-R", endpoint_server], check=False)

    result = run(["ssh-keyscan", endpoint_server])
    known_hosts = SSH_DIR / "known_hosts"
    known_hosts.touch(mode=0o600, exist_ok=True)
    with known_hosts.open("a") as f:
        f.write(result.stdout)


def add_authorized_key(server_public_key):
    SSH_DIR.mkdir(mode=0o700, exist_ok=True)
    auth_keys = SSH_DIR / "authorized_keys"
    tmp = auth_keys.with_suffix(".tmp")
    tmp.write_text(server_public_key.strip() + "\n")
    tmp.chmod(0o600)
    tmp.rename(auth_keys)


def _backup_ssh_files():
    files = [
        SSH_DIR / KEY_NAME,
        SSH_DIR / f"{KEY_NAME}.pub",
        SSH_DIR / LEGACY_KEY_NAME,
        SSH_DIR / f"{LEGACY_KEY_NAME}.pub",
        SSH_DIR / "authorized_keys",
    ]
    backups = {}
    for path in files:
        if path.exists():
            bak = path.parent / (path.name + ".bak")
            bak.write_bytes(path.read_bytes())
            bak.chmod(path.stat().st_mode)
            backups[path] = bak
    return backups


def _restore_ssh_files(backups):
    for path, bak in backups.items():
        try:
            bak.rename(path)
        except OSError:
            pass


def _cleanup_backups(backups):
    for bak in backups.values():
        bak.unlink(missing_ok=True)


def fix_permissions():
    run(["chmod", "700", str(SSH_DIR)])
    key_path = SSH_DIR / KEY_NAME
    for path in [key_path, SSH_DIR / "authorized_keys", SSH_DIR / "known_hosts"]:
        if path.exists():
            run(["chmod", "600", str(path)])
    pub = key_path.with_suffix(".pub")
    if pub.exists():
        run(["chmod", "644", str(pub)])


def update_timezone(ntp_server, timezone):
    run(["sudo", str(BASE_DIR / "src/setup/update_timezone.sh"), ntp_server, timezone])


def kill_ssh_connections():
    run(["pkill", "-u", DEVICE_USER, "sshd"], check=False)


def restart_services():
    run(["sudo", "systemctl", "enable", "video-record.service"])
    run(["sudo", "systemctl", "enable", "video-upload.service"])
    run(["sudo", "systemctl", "restart", "video-record.service"])
    run(["sudo", "systemctl", "restart", "video-upload.service"])


def setup_step(name, fn, *args):
    """Run one setup step, logging start/ok/failure (the failure reason is logged, then re-raised)."""
    log.info("setup step %s: start", name)
    try:
        result = fn(*args)
    except Exception as e:
        log.error("setup step %s: FAILED: %s", name, error_text(e), exc_info=True)
        raise
    log.info("setup step %s: ok", name)
    return result


def ota_state():
    try:
        data = json.loads((OTA_DIR / "state.json").read_text())
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"state": "idle"}


def write_ota_state(state, mode, from_version, to_version, error=""):
    OTA_DIR.mkdir(parents=True, exist_ok=True)
    path = OTA_DIR / "state.json"
    tmp = path.with_suffix(".tmp")
    body = {
        "state": state,
        "mode": mode,
        "from": from_version,
        "to": to_version,
        "error": error,
        "updated": int(time.time()),
    }
    tmp.write_text(json.dumps(body))
    tmp.chmod(0o644)
    tmp.replace(path)


def ota_busy():
    """True while an update/rollback is in flight. A 'running' state without a live unit expires, so a crash cannot wedge OTA."""
    try:
        unit = run(["systemctl", "is-active", OTA_UNIT], check=False).stdout.strip()
    except Exception:
        unit = "unknown"
    if unit in ("active", "activating"):
        return True
    state = ota_state()
    return state.get("state") == "running" and time.time() - state.get("updated", 0) < OTA_START_GRACE_SECONDS


def package_name(name):
    """Normalized member path, or None if unsafe (absolute or escaping the package root)."""
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts:
        return None
    return str(PurePosixPath(*[p for p in path.parts if p != "."])) or "."


def validate_package(tar_path):
    """Return the members of a safe, complete OTA package. Raises ValueError otherwise."""
    try:
        tar = tarfile.open(tar_path, "r:gz")
    except (tarfile.TarError, OSError) as e:
        raise ValueError(f"not a valid tar.gz: {e}")
    with tar:
        try:
            members = tar.getmembers()
        except (tarfile.TarError, OSError, EOFError) as e:
            raise ValueError(f"corrupt archive: {e}")
        names = set()
        total = 0
        for m in members:
            name = package_name(m.name)
            if name is None:
                raise ValueError(f"unsafe path in package: {m.name}")
            if not (m.isfile() or m.isdir()):
                raise ValueError(f"only files and directories are allowed: {m.name}")
            total += m.size
            names.add(name)
        if total > OTA_MAX_UNPACKED_BYTES:
            raise ValueError("package too large when unpacked")
    missing = [f for f in OTA_REQUIRED_FILES if f not in names]
    if missing:
        raise ValueError(f"package missing: {', '.join(missing)}")
    return members


def extract_package(tar_path, members, dest):
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    kwargs = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
    with tarfile.open(tar_path, "r:gz") as tar:
        tar.extractall(dest, members=members, **kwargs)


def get_iface_ip(iface):
    try:
        result = run(["ip", "-4", "-o", "addr", "show", iface], check=False)
        if "inet " in result.stdout:
            return result.stdout.split("inet ")[1].split("/")[0].strip()
    except Exception:
        pass
    return None


@ttl_cache(15)
def get_vpn_ip():
    return get_iface_ip("wg0")


def get_recording_status():
    try:
        result = run(["sudo", "systemctl", "is-active", "video-record.service"], check=False)
        state = result.stdout.strip().lower()
        return 4 if state in ("active", "reloading") else 3
    except Exception:
        return 2


@ttl_cache(3600)
def get_pi_model():
    """e.g. "Raspberry Pi 4 Model B Rev 1.5" from the device tree; None if unavailable."""
    try:
        return Path("/proc/device-tree/model").read_bytes().rstrip(b"\x00").decode().strip() or None
    except OSError:
        return None


def get_uptime_seconds():
    try:
        with open("/proc/uptime") as f:
            seconds = float(f.readline().split()[0])
        return int(seconds) if seconds >= 0 else None
    except Exception:
        return None


def get_memory_bytes():
    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                key, _, value = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    info[key] = int(value.strip().split()[0])
        total_kb = info.get("MemTotal")
        avail_kb = info.get("MemAvailable")
        if total_kb is None or avail_kb is None or total_kb <= 0:
            return None, None
        avail_kb = max(0, min(avail_kb, total_kb))
        return total_kb * 1024, (total_kb - avail_kb) * 1024
    except Exception:
        return None, None


def get_disk_bytes():
    try:
        usage = shutil.disk_usage("/")
        if usage.total <= 0:
            return None, None, None, None
        used_percent = round(usage.used / usage.total * 100)
        return usage.total, usage.used, usage.free, used_percent
    except Exception:
        return None, None, None, None


def _read_cpu_times():
    with open("/proc/stat") as f:
        fields = [int(x) for x in f.readline().split()[1:9]]
    idle = fields[3] + fields[4]
    total = sum(fields)
    return total, idle


_last_cpu_sample = None


def get_cpu_percent():
    global _last_cpu_sample
    try:
        total, idle = _read_cpu_times()
    except Exception:
        return None
    previous = _last_cpu_sample
    _last_cpu_sample = (total, idle)
    if previous is None:
        return None
    total_delta = total - previous[0]
    idle_delta = idle - previous[1]
    if total_delta <= 0 or idle_delta < 0:
        return None
    idle_delta = min(idle_delta, total_delta)
    percent = (total_delta - idle_delta) / total_delta * 100
    return max(0.0, min(100.0, percent))


@ttl_cache(5)
def get_cpu_freq_mhz():
    try:
        output = subprocess.check_output(["vcgencmd", "measure_clock", "arm"], stderr=subprocess.DEVNULL).decode().strip()
        hz = int(output.split("=")[1])
    except Exception:
        try:
            with open("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq") as f:
                hz = int(f.readline().strip()) * 1000
        except Exception:
            return None
    if hz <= 0:
        return None
    return (hz + 500000) // 1000000


@ttl_cache(5)
def get_throttle_state():
    try:
        output = subprocess.check_output(["vcgencmd", "get_throttled"], stderr=subprocess.DEVNULL).decode().strip()
        raw = int(output.split("=")[1].strip(), 0)
        if raw < 0:
            return None, None
        return raw & 0xF, (raw >> 16) & 0xF
    except Exception:
        return None, None


@ttl_cache(5)
def get_cpu_temp_c():
    try:
        output = subprocess.check_output(["vcgencmd", "measure_temp"], stderr=subprocess.DEVNULL).decode().strip()
        value = output.split("=")[1]
        if value.endswith("'C"):
            value = value[:-2]
    except Exception:
        try:
            with open("/sys/class/thermal/thermal_zone0/temp") as f:
                value = str(int(f.readline().strip()) / 1000)
        except Exception:
            return None
    try:
        celsius = float(value)
    except ValueError:
        return None
    return celsius if 0 < celsius <= 150 else None


SHM_DIR = Path("/dev/shm")
UPLOAD_PAUSED_FILE = SHM_DIR / "upload_paused"
# Pause upload ends by itself after this many seconds (upload.sh reads the end
# time from the flag file; it also resumes early when the SD card is too full).
try:
    UPLOAD_PAUSE_MAX_S = max(int(os.environ.get("UPLOAD_PAUSE_MAX_S", "1800")), 60)
except ValueError:
    UPLOAD_PAUSE_MAX_S = 1800
LAST_UPLOAD_FILE = SHM_DIR / "last_upload_epoch"
WIFI_IFACE = "wlan0"
NTP_SYNC_FILE = Path("/run/systemd/timesync/synchronized")
STATUS_SERVICES = [
    "fleet-agent",
    "video-record",
    "video-upload",
    "health-agent",
]


def pct(part, total):
    if part is None or not total:
        return None
    return round(max(0.0, min(100.0, part / total * 100)), 1)


def get_swap_percent():
    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                key, _, value = line.partition(":")
                if key in ("SwapTotal", "SwapFree"):
                    info[key] = int(value.strip().split()[0])
        total = info.get("SwapTotal")
        if not total:
            return 0.0 if total == 0 else None
        return pct(total - info["SwapFree"], total)
    except Exception:
        return None


def get_tmpfs_percent():
    try:
        usage = shutil.disk_usage(SHM_DIR)
        return pct(usage.used, usage.total)
    except Exception:
        return None


def is_root_read_only():
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 4 and parts[1] == "/":
                    return 1 if "ro" in parts[3].split(",") else 0
    except Exception:
        pass
    return None


@ttl_cache(5)
def get_wifi_signal_dbm():
    try:
        result = run(["iw", "dev", WIFI_IFACE, "link"], check=False)
        for line in result.stdout.splitlines():
            line = line.strip()
            if line.startswith("signal:"):
                return float(line.split()[1])
    except Exception:
        pass
    return None


@ttl_cache(15)
def active_iface():
    if get_iface_ip("eth0"):
        return "eth0"
    if get_iface_ip(WIFI_IFACE):
        return WIFI_IFACE
    return None


def _read_net_bytes(iface):
    with open("/proc/net/dev") as f:
        for line in f:
            name, _, rest = line.partition(":")
            if name.strip() == iface:
                fields = rest.split()
                return int(fields[0]), int(fields[8])  # rx, tx
    return None


_last_net_sample = None


def get_net_kbps():
    """(tx_kbps, rx_kbps) since the previous call; (None, None) on the first call."""
    global _last_net_sample
    iface = active_iface()
    if not iface:
        _last_net_sample = None
        return None, None
    try:
        counters = _read_net_bytes(iface)
    except Exception:
        counters = None
    if counters is None:
        _last_net_sample = None
        return None, None
    now = time.monotonic()
    previous = _last_net_sample
    _last_net_sample = (iface, now, counters)
    if previous is None or previous[0] != iface or now <= previous[1]:
        return None, None
    elapsed = now - previous[1]
    rx = max(0, counters[0] - previous[2][0])
    tx = max(0, counters[1] - previous[2][1])
    return round(tx * 8 / 1000 / elapsed, 1), round(rx * 8 / 1000 / elapsed, 1)


def parse_service_states(output):
    """Parse `systemctl show` output (one block per unit, blank-line separated)."""
    states = {}
    for block in output.strip().split("\n\n"):
        props = dict(line.partition("=")[::2] for line in block.splitlines())
        unit = props.get("Id", "").strip()
        if not unit:
            continue
        restarts = props.get("NRestarts", "").strip()
        states[unit.removesuffix(".service")] = {
            "state": props.get("ActiveState", "").strip() or "unknown",
            "restarts": int(restarts) if restarts.isdigit() else None,
        }
    return states


@ttl_cache(5)
def get_service_states():
    """{"name": {"state": ActiveState, "restarts": NRestarts}} for all status services, one systemctl call."""
    unknown = {"state": "unknown", "restarts": None}
    try:
        cmd = ["systemctl", "show", *[f"{n}.service" for n in STATUS_SERVICES]]
        cmd += ["-p", "Id", "-p", "ActiveState", "-p", "NRestarts"]
        parsed = parse_service_states(run(cmd, check=False).stdout)
    except Exception:
        parsed = {}
    return {name: parsed.get(name, unknown) for name in STATUS_SERVICES}


@ttl_cache(60)
def get_tz_ntp():
    tz = ntp = None
    try:
        tz = run(["timedatectl", "show", "-p", "Timezone", "--value"], check=False).stdout.strip() or None
    except Exception:
        pass
    try:
        ntp = (
            run(["timedatectl", "show-timesync", "-p", "ServerName", "--value"], check=False).stdout.strip() or None
        )
    except Exception:
        pass
    return tz, ntp


def get_time_info(now=None):
    now = time.time() if now is None else now
    synced = NTP_SYNC_FILE.exists()
    synced_epoch = None
    if synced:
        try:
            synced_epoch = int(NTP_SYNC_FILE.stat().st_mtime)
        except OSError:
            pass
    tz, ntp = get_tz_ntp()
    return {
        "valid": synced,
        "epoch_ms": int(now * 1000),
        "local": time.strftime("%Y%m%d-%H%M%S", time.localtime(now)),
        "tz": tz,
        "ntp": ntp,
        "synced_epoch": synced_epoch,
    }


def get_disk_info():
    total, _, free, used_percent = get_disk_bytes()
    read_only = is_root_read_only()
    return {
        "mounted": True,
        "health": None if read_only is None else ("read_only" if read_only else "ok"),
        "total_mb": None if total is None else total // (1024 * 1024),
        "free_mb": None if free is None else free // (1024 * 1024),
        "used_percent": used_percent,
    }


def list_mp4(directory):
    try:
        with os.scandir(directory) as it:
            return [e for e in it if e.name.lower().endswith(".mp4")]
    except OSError:
        return None


@ttl_cache(30)
def scan_queue():
    """Count mp4 files and find the oldest mtime. Cached: unsync can hold tens of thousands of files."""
    backlog = list_mp4(BACKLOG_DIR_PATH)
    unsync = list_mp4(UNSYNC_DIR_PATH)
    ram = list_mp4(SHM_DIR)
    oldest = None
    for entries in (backlog, unsync, ram):
        for e in entries or []:
            try:
                mtime = e.stat().st_mtime
            except OSError:
                continue
            if oldest is None or mtime < oldest:
                oldest = mtime
    return {
        "ram_count": None if ram is None else len(ram),
        "sd_count": None if backlog is None else len(backlog),
        "sd_unsync": None if unsync is None else len(unsync),
        "oldest_mtime": oldest,
    }


def get_queue(now_epoch):
    scan = scan_queue()
    try:
        last_upload = int(LAST_UPLOAD_FILE.read_text().strip())
    except (OSError, ValueError):
        last_upload = None
    oldest = scan["oldest_mtime"]
    return {
        "paused": 1 if UPLOAD_PAUSED_FILE.exists() else 0,
        "pause_resume_in_sec": pause_resume_in(now_epoch),
        "ram_count": scan["ram_count"],
        "sd_count": scan["sd_count"],
        "sd_unsync": scan["sd_unsync"],
        "oldest_unuploaded_file_age_sec": None if oldest is None else max(0, int(now_epoch - oldest)),
        "last_uploaded_video_epoch": last_upload,
        "sec_since_last_uploaded_video": None if last_upload is None else max(0, int(now_epoch) - last_upload),
    }


BATTERY_FILE = Path(os.environ.get("THC_BATTERY_FILE", "/dev/shm/thc/battery.json"))
BATTERY_STALE_S = 180  # health-agent writes every 30 s


# Unit without a battery board (power bank only): report this source instead of
# "not connected yet", so the console shows Main.
BATTERY_NO_SIGNAL_SOURCE = os.environ.get("BATTERY_NO_SIGNAL_SOURCE", "").strip().lower()


def get_battery():
    """{"source", "on_backup_s", "percent", "low", "configured", "age_s"} from
    health-agent. source is "main" or "backup" from the power board signal
    (BATTERY_GPIO); None when no signal is set up or the reading is stale, or
    BATTERY_NO_SIGNAL_SOURCE ("main") when the unit has no battery signal at all."""
    try:
        data = json.loads(BATTERY_FILE.read_text())
    except (OSError, ValueError):
        default = BATTERY_NO_SIGNAL_SOURCE if BATTERY_NO_SIGNAL_SOURCE in ("main", "backup") else None
        return {"source": default, "on_backup_s": None, "percent": None, "low": False,
                "configured": False, "age_s": None}
    age = time.time() - float(data.get("updated", 0))
    stale = age > BATTERY_STALE_S
    percent = None if stale else data.get("percent")
    source = None if stale else data.get("source")
    return {"source": source if source in ("main", "backup") else None,
            "on_backup_s": None if stale else data.get("on_backup_s"),
            "percent": percent, "low": bool(data.get("low")) and percent is not None,
            "configured": bool(data.get("configured")), "age_s": round(age)}


SHUTDOWN_FLAG = Path(os.environ.get("THC_SHUTDOWN_FLAG", "/dev/shm/thc/shutting_down"))
SHUTDOWN_SEEN = Path(os.environ.get("THC_SHUTDOWN_SEEN", "/dev/shm/thc/shutdown_seen"))


def is_shutting_down():
    return SHUTDOWN_FLAG.exists()


def mark_shutdown_seen():
    """The server's watcher read the flag: health-agent may power off now."""
    try:
        SHUTDOWN_SEEN.write_text(str(time.time()))
    except OSError:
        pass


def build_status():
    mem_total, mem_used = get_memory_bytes()
    throttle_current, throttle_occurred = get_throttle_state()
    tx_kbps, rx_kbps = get_net_kbps()
    uptime = get_uptime_seconds()
    now_epoch = time.time()
    cpu = get_cpu_percent()
    services = get_service_states()
    return {
        "uid": get_device_uid(),
        "version": read_version(),
        "model": get_pi_model(),
        "ip": get_local_ip(),
        "ip_vpn": get_vpn_ip(),
        "uptime_s": uptime,
        "uptime_b": None if uptime is None else int(now_epoch) - uptime,
        "shutting_down": is_shutting_down(),
        "time": get_time_info(now_epoch),
        "hardware": {
            "cpu_percent": None if cpu is None else round(cpu, 1),
            "ram_percent": pct(mem_used, mem_total),
            "temp_c": get_cpu_temp_c(),
            "cpu_freq_mhz": get_cpu_freq_mhz(),
            "throttle_current": throttle_current,
            "throttle_occurred": throttle_occurred,
        },
        "battery": get_battery(),
        "os_health": {
            "swap_percent": get_swap_percent(),
            "tmpfs_percent": get_tmpfs_percent(),
            "fs_read_only": is_root_read_only(),
        },
        "network": {
            "wifi_signal_dbm": get_wifi_signal_dbm(),
            "tx_kbps": tx_kbps,
            "rx_kbps": rx_kbps,
        },
        "camera": {name: read_camera_value(name) for name in CAMERA_SETTINGS},
        "recorder": {"enabled": services[RECORD_SERVICE.removesuffix(".service")]["state"] in ("active", "reloading")},
        "disk": get_disk_info(),
        "queue": get_queue(now_epoch),
        "services": services,
    }


# name -> (v4l2 control, default, min, max, label, prerequisite v4l2 controls).
# Ranges are from `v4l2-ctl --list-ctrls` on the bcm2835 camera. Defaults for the
# first four and video_bitrate match record.sh's tuned values, the rest are hardware
# defaults that record.sh only applies once a value was saved.
# Prerequisites are applied first: a manual mode must be active for the value to stick.
# Left out on purpose: rotate, h264_level, h264_profile (cannot change while streaming),
# repeat_sequence_header (set by record.sh).
# exposure_mode uses the v4l2 auto_exposure values: 0 = auto, 1 = manual. In manual
# mode record.sh runs its gain lock and applies "exposure"; in auto mode it skips both.
# A None control is not a v4l2 control: the value is only saved for record.sh.
# Under CAMERA_STACK=libcamera the same values (v4l2 units) are converted to
# libcamera-vid options by libcamera_capture.sh, which lists the ones it ignores.
def _env_framerate():
    try:
        return min(max(int(os.environ.get("FRAMERATE", "10")), 5), 30)
    except ValueError:
        return 10


CAMERA_SETTINGS = {
    "exposure_mode": ("auto_exposure", 0, 0, 1, "Exposure mode (0=auto, 1=manual)", []),
    "ae_max_shutter_ms": (None, 33, 0, 100, "Auto exposure max shutter (ms, 0=stock tuning, libcamera only)", []),
    "ae_max_gain": (None, 8, 1, 16, "Auto exposure max gain (x, libcamera only)", []),
    "denoise": (None, 0, 0, 3, "Denoise (libcamera only: 0=auto 1=off 2=fast 3=hq)", []),
    "exposure": ("exposure_time_absolute", 550, 1, 10000, "Exposure time", ["auto_exposure=1"]),
    "brightness": ("brightness", 60, 0, 100, "Brightness", []),
    "contrast": ("contrast", 50, -100, 100, "Contrast", []),
    "sharpness": ("sharpness", 80, -100, 100, "Sharpness", []),
    "saturation": ("saturation", 0, -100, 100, "Saturation", []),
    "exposure_bias": ("auto_exposure_bias", 12, 0, 24, "Exposure bias (index, 12 = 0 EV)", []),
    "exposure_dynamic_framerate": ("exposure_dynamic_framerate", 0, 0, 1, "Dynamic framerate", []),
    "iso_auto": ("iso_sensitivity_auto", 1, 0, 1, "ISO auto (0=manual, 1=auto)", []),
    "iso": ("iso_sensitivity", 0, 0, 4, "ISO index (0=auto 1=100 2=200 3=400 4=800)", ["iso_sensitivity_auto=0"]),
    "white_balance_preset": ("white_balance_auto_preset", 1, 0, 10, "White balance preset (0=off, 1=auto)", []),
    "red_balance": ("red_balance", 1000, 1, 7999, "Red balance (manual WB)", ["white_balance_auto_preset=0"]),
    "blue_balance": ("blue_balance", 1000, 1, 7999, "Blue balance (manual WB)", ["white_balance_auto_preset=0"]),
    "metering_mode": ("exposure_metering_mode", 0, 0, 3, "Metering (0=avg 1=center 2=spot 3=matrix)", []),
    "scene_mode": ("scene_mode", 0, 0, 13, "Scene mode (0=none)", []),
    "image_stabilization": ("image_stabilization", 0, 0, 1, "Image stabilization", []),
    "color_effects": ("color_effects", 0, 0, 15, "Color effect (0=none)", []),
    "color_effects_cbcr": ("color_effects_cbcr", 32896, 0, 65535, "Color effect CbCr", []),
    "horizontal_flip": ("horizontal_flip", 0, 0, 1, "Horizontal flip", []),
    "vertical_flip": ("vertical_flip", 0, 0, 1, "Vertical flip", []),
    "power_line_frequency": ("power_line_frequency", 1, 0, 3, "Power line (0=off 1=50Hz 2=60Hz 3=auto)", []),
    # None control: saved to ~/framerate.txt and read by record.sh at start
    # (overrides FRAMERATE in .env). Saving it also sets i_frame_period to the
    # same number, so a keyframe still comes every 1 s and the 10 s files are
    # still cut on a keyframe.
    "framerate": (None, _env_framerate(), 5, 30, "Frame rate (fps, keyframe every 1 s; above 15 fps denoise hq becomes fast)", []),
    "bitrate": ("video_bitrate", 1500000, 25000, 25000000, "Video bitrate (bit/s)", []),
    "i_frame_period": ("h264_i_frame_period", 60, 0, 2147483647, "H.264 I-frame period", []),
    "min_qp": ("h264_minimum_qp_value", 0, 0, 51, "H.264 min QP", []),
    "max_qp": ("h264_maximum_qp_value", 0, 0, 51, "H.264 max QP", []),
    "compression_quality": ("compression_quality", 30, 1, 100, "JPEG quality", []),
}


def camera_catalog():
    return [
        {"name": name, "label": label, "min": lo, "max": hi, "default": default, "value": read_camera_value(name)}
        for name, (_, default, lo, hi, label, _) in CAMERA_SETTINGS.items()
    ]


def read_camera_value(name):
    default = CAMERA_SETTINGS[name][1]
    try:
        return int((CONFIG_DIR / f"{name}.txt").read_text().strip())
    except (OSError, ValueError):
        return default


def write_camera_value(name, value):
    path = CONFIG_DIR / f"{name}.txt"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(f"{value}\n")
    tmp.replace(path)


def camera_stack():
    """"legacy" (bcm2835-v4l2, default) or "libcamera", from CAMERA_STACK in .env."""
    return os.environ.get("CAMERA_STACK", "legacy").strip().lower() or "legacy"


# libcamera-vid takes settings only at start: restart the recorder once changes stop
# arriving, so a dialog saving several values causes one restart, not one each.
RECORDER_RESTART_DELAY = 3.0
_recorder_restart_timer = None
_recorder_restart_lock = threading.Lock()
_recording_action_lock = threading.Lock()   # POST /api/services/recording


def _restart_recorder_if_active():
    try:
        state = run(["sudo", "systemctl", "is-active", RECORD_SERVICE], check=False).stdout.strip()
        if state in ("active", "activating", "reloading"):
            log.info("camera settings changed, restarting %s", RECORD_SERVICE)
            run(["sudo", "systemctl", "restart", RECORD_SERVICE])
    except Exception as e:
        log.error("recorder restart after camera change failed: %s", e)


def schedule_recorder_restart():
    global _recorder_restart_timer
    with _recorder_restart_lock:
        if _recorder_restart_timer is not None:
            _recorder_restart_timer.cancel()
        _recorder_restart_timer = threading.Timer(RECORDER_RESTART_DELAY, _restart_recorder_if_active)
        _recorder_restart_timer.daemon = True
        _recorder_restart_timer.start()


def apply_camera_value(name, value):
    """Apply live with v4l2-ctl (legacy) or by restarting the recorder (libcamera).
    Returns (applied, error)."""
    control, _, _, _, _, prereqs = CAMERA_SETTINGS[name]
    if camera_stack() == "libcamera":
        schedule_recorder_restart()
        return True, None
    if control is None:
        return True, None
    try:
        for prereq in prereqs:
            run(["v4l2-ctl", "-d", VIDEO_DEVICE, "-c", prereq])
        run(["v4l2-ctl", "-d", VIDEO_DEVICE, "-c", f"{control}={value}"])
        return True, None
    except Exception as e:
        return False, (getattr(e, "stderr", None) or str(e)).strip()


def get_recording_state():
    try:
        result = run(["sudo", "systemctl", "is-active", RECORD_SERVICE], check=False)
        state = result.stdout.strip().lower() or "unknown"
    except Exception:
        state = "unknown"
    return {"active": state in ("active", "reloading"), "state": state, "status": get_recording_status()}


def pause_resume_in(now_epoch=None, path=None):
    """Seconds until a paused upload resumes by itself, or None (not paused,
    or an old flag without an end time)."""
    try:
        until = int((path or UPLOAD_PAUSED_FILE).read_text().strip() or 0)
    except (OSError, ValueError):
        return None
    if until <= 0:
        return None
    now = int(time.time() if now_epoch is None else now_epoch)
    return max(0, until - now)


def get_uploader_state():
    """Uploads run unless the pause flag (checked by upload.sh) exists."""
    paused = UPLOAD_PAUSED_FILE.exists()
    return {"active": not paused, "paused": paused,
            "resume_in_sec": pause_resume_in() if paused else None}


def set_uploader_paused(paused, path=None, now_epoch=None):
    """Pause writes the end time (epoch) into the flag, so upload.sh resumes by
    itself after UPLOAD_PAUSE_MAX_S. Resume removes the flag."""
    path = path or UPLOAD_PAUSED_FILE
    if paused:
        now = int(time.time() if now_epoch is None else now_epoch)
        path.write_text(f"{now + UPLOAD_PAUSE_MAX_S}\n")
    else:
        path.unlink(missing_ok=True)


@ttl_cache(60)
def read_version():
    try:
        return VERSION_FILE.read_text().strip() or "unknown"
    except OSError:
        return "unknown"


@ttl_cache(15)
def get_local_ip():
    """eth0 if it has an address (Pi 4B), else wlan0 (Pi Zero)."""
    return get_iface_ip("eth0") or get_iface_ip("wlan0")


def beacon_loop():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    while True:
        ip = get_local_ip()
        if ip:
            payload = json.dumps({"uid": get_device_uid(), "ip": ip, "port": PORT, "version": read_version()}).encode()
            try:
                sock.sendto(payload, ("255.255.255.255", BEACON_PORT))
            except OSError:
                pass
        time.sleep(BEACON_INTERVAL)


class FleetHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log.info("%s " + fmt, self.address_string(), *args)

    def send_json(self, code, body):
        payload = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", len(payload))
        self.end_headers()
        self.wfile.write(payload)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, ValueError):
            self.send_json(400, {"error": "invalid JSON"})
            return None
        if not isinstance(data, dict):
            self.send_json(400, {"error": "body must be a JSON object"})
            return None
        return data

    def camera_name(self):
        prefix = "/api/camera/"
        if self.path.startswith(prefix):
            name = self.path[len(prefix):]
            if name in CAMERA_SETTINGS:
                return name
        return None

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path in ("/api/status", "/status"):
            status = build_status()
            if status.get("shutting_down") and "watcher=1" in query.split("&"):
                mark_shutdown_seen()
            self.send_json(200, status)
        elif self.path == "/api/services/recording":
            self.send_json(200, get_recording_state())
        elif self.path == "/api/services/uploader":
            self.send_json(200, get_uploader_state())
        elif self.path == "/api/update":
            self.send_json(200, {**ota_state(), "version": read_version()})
        elif self.path == "/api/camera":
            self.send_json(200, {"settings": camera_catalog()})
        elif self.camera_name():
            name = self.camera_name()
            self.send_json(200, {"name": name, "value": read_camera_value(name)})
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/setup":
            self.handle_setup()
        elif self.path == "/api/services/recording":
            self.handle_recording()
        elif self.path == "/api/services/uploader":
            self.handle_uploader()
        elif self.path == "/api/update":
            self.handle_update()
        elif self.path == "/api/update/rollback":
            self.handle_rollback()
        elif self.camera_name():
            self.handle_camera(self.camera_name())
        else:
            self.send_json(404, {"error": "not found"})

    def start_ota(self, mode, from_version, to_version):
        """Record the job and start the updater in its own cgroup (it must outlive a fleet-agent restart)."""
        (OTA_DIR / "mode").write_text(mode + "\n")
        write_ota_state("running", mode, from_version, to_version)
        log.info("ota %s: starting %s -> %s", mode, from_version, to_version)
        try:
            run(OTA_START_CMD)
        except Exception as e:
            error = error_text(e)
            log.error("ota %s: failed to start updater: %s", mode, error)
            write_ota_state("failed", mode, from_version, to_version, error)
            self.send_json(500, {"error": error})
            return False
        return True

    def handle_update(self):
        sha256 = self.headers.get("X-Sha256", "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            self.send_json(400, {"error": "X-Sha256 header (hex sha256 of the body) is required"})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = 0
        if length <= 0:
            self.send_json(400, {"error": "Content-Length required"})
            return
        if length > OTA_MAX_BYTES:
            self.send_json(413, {"error": f"package larger than {OTA_MAX_BYTES} bytes"})
            return
        if ota_busy():
            self.send_json(409, {"error": "update already in progress"})
            return

        OTA_DIR.mkdir(parents=True, exist_ok=True)
        package = OTA_DIR / "pkg.tar.gz"
        digest = hashlib.sha256()
        try:
            self.connection.settimeout(60)
            with package.open("wb") as f:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    digest.update(chunk)
                    f.write(chunk)
                    remaining -= len(chunk)
        except OSError as e:
            log.error("ota update: upload failed: %s", e)
            package.unlink(missing_ok=True)
            self.send_json(500, {"error": f"upload failed: {e}"})
            return
        if remaining or digest.hexdigest() != sha256:
            log.warning("ota update rejected: incomplete upload or sha256 mismatch (%d bytes missing)", remaining)
            package.unlink(missing_ok=True)
            self.send_json(400, {"error": "incomplete upload or sha256 mismatch"})
            return

        staging = OTA_DIR / "staging"
        try:
            members = validate_package(package)
            extract_package(package, members, staging)
            to_version = (staging / "version.txt").read_text().strip() or "unknown"
        except (ValueError, OSError) as e:
            log.error("ota update rejected: package invalid: %s", e)
            shutil.rmtree(staging, ignore_errors=True)
            package.unlink(missing_ok=True)
            self.send_json(400, {"error": str(e)})
            return

        from_version = read_version()
        if self.start_ota("update", from_version, to_version):
            self.send_json(202, {"status": "started", "from": from_version, "to": to_version})

    def handle_rollback(self):
        if ota_busy():
            self.send_json(409, {"error": "update already in progress"})
            return
        if not (OTA_DIR / "prev" / "ready").exists():
            self.send_json(409, {"error": "no snapshot to roll back to"})
            return
        try:
            to_version = (OTA_DIR / "prev" / "version").read_text().strip() or "unknown"
        except OSError:
            to_version = "unknown"
        from_version = read_version()
        if self.start_ota("rollback", from_version, to_version):
            self.send_json(202, {"status": "started", "from": from_version, "to": to_version})

    def handle_uploader(self):
        data = self.read_json()
        if data is None:
            return
        action = data.get("action")
        if action is None and isinstance(data.get("enabled"), bool):
            action = "start" if data["enabled"] else "stop"
        if action not in ("start", "stop"):
            self.send_json(400, {"error": "action must be start or stop"})
            return
        try:
            set_uploader_paused(action == "stop")
        except OSError as e:
            self.send_json(500, {"error": str(e)})
            return
        self.send_json(200, get_uploader_state())

    def handle_recording(self):
        data = self.read_json()
        if data is None:
            return
        action = data.get("action")
        if action is None and isinstance(data.get("enabled"), bool):
            action = "start" if data["enabled"] else "stop"
        if action not in ("start", "stop", "restart"):
            self.send_json(400, {"error": "action must be start, stop or restart"})
            return
        # One start/stop at a time. The API is threaded, so a second click (another
        # console window, "Start all", a test tool) is refused, not queued.
        if not _recording_action_lock.acquire(blocking=False):
            self.send_json(409, {"error": "busy: another start/stop is still running"})
            return
        try:
            run(["sudo", "systemctl", action, RECORD_SERVICE])
            get_service_states.clear()
        except Exception as e:
            self.send_json(500, {"error": getattr(e, "stderr", None) or str(e)})
            return
        finally:
            _recording_action_lock.release()
        self.send_json(200, get_recording_state())

    def handle_camera(self, name):
        data = self.read_json()
        if data is None:
            return
        value = data.get("value")
        if isinstance(value, bool) or not isinstance(value, int):
            self.send_json(400, {"error": "value must be an integer"})
            return
        _, _, lo, hi, _, _ = CAMERA_SETTINGS[name]
        if not lo <= value <= hi:
            self.send_json(400, {"error": f"{name} must be between {lo} and {hi}"})
            return
        try:
            write_camera_value(name, value)
            # A manual exposure time only sticks in manual mode (its prereq switches the
            # camera there), so save that mode too or record.sh would revert to auto.
            if name == "exposure":
                write_camera_value("exposure_mode", 1)
            if name == "framerate":
                write_camera_value("i_frame_period", value)
        except OSError as e:
            self.send_json(500, {"error": str(e)})
            return
        applied, error = apply_camera_value(name, value)
        body = {"name": name, "value": value, "applied": applied}
        if error:
            body["error"] = error
        self.send_json(200, body)

    def handle_setup(self):
        data = self.read_json()
        if data is None:
            return

        required = ["server_public_key", "endpoint_dir", "endpoint_server", "ntp_server", "timezone"]
        missing = [k for k in required if not data.get(k)]
        if missing:
            log.warning("setup rejected: missing fields: %s", ", ".join(missing))
            self.send_json(400, {"error": f"missing fields: {', '.join(missing)}"})
            return

        server_public_key = data["server_public_key"]
        endpoint_dir = data["endpoint_dir"]
        endpoint_server = data["endpoint_server"]
        ntp_server = data["ntp_server"]
        timezone = data["timezone"]

        if not ping_server(ntp_server):
            log.warning("setup rejected: cannot reach ntp_server %s", ntp_server)
            self.send_json(400, {"error": f"cannot reach ntp_server: {ntp_server}"})
            return

        backups = _backup_ssh_files()
        try:
            device_uid = setup_step("get_device_uid", get_device_uid)
            setup_step("update_env", update_env, endpoint_dir, endpoint_server)
            setup_step("regenerate_ssh_key", regenerate_ssh_key, device_uid)
            setup_step("update_known_hosts", update_known_hosts, ntp_server)
            setup_step("add_authorized_key", add_authorized_key, server_public_key)
            setup_step("fix_permissions", fix_permissions)
            setup_step("update_timezone", update_timezone, ntp_server, timezone)
            setup_step("kill_ssh_connections", kill_ssh_connections)
            setup_step("restart_services", restart_services)
            device_public_key = setup_step("read_public_key", lambda: (SSH_DIR / f"{KEY_NAME}.pub").read_text().strip())
        except Exception as e:
            log.error("setup failed, restoring ssh files")
            _restore_ssh_files(backups)
            self.send_json(500, {"error": error_text(e)})
            return

        _cleanup_backups(backups)
        log.info("setup complete for device %s", device_uid)
        self.send_json(200, {"device_uid": device_uid, "device_public_key": device_public_key})


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    threading.Thread(target=beacon_loop, daemon=True).start()
    # Threaded: a slow request (e.g. stopping the recorder, which can take
    # seconds) must not block /api/status, or the console shows the device
    # offline while it is on.
    server = ThreadingHTTPServer(("", PORT), FleetHandler)
    server.daemon_threads = True
    log.info("Listening on port %s", PORT)
    server.serve_forever()
