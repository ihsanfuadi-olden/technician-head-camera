#!/usr/bin/env python3

"""
Health agent for the head camera. Each task runs in
its own thread and a failure in one never stops the others.

Tasks
- led:        turn off the Raspberry Pi ACT/PWR LEDs (once at startup)
- network:    wifi/ethernet policy (disable wifi when ethernet is in use,
              reconnect to the target SSID when on wifi only)
- wireguard:  ping the VPN server, restart wg0 when unreachable
- cpu_log:    hourly CPU/memory/throttling log in ~/data
- disk:       delete the oldest video files when the disk is nearly full
- button:     push button (GPIO 22) toggles video-record; GPIO 12 confirms
              start/stop/error, either as LRA haptic effects through hardware
              PWM (FEEDBACK_MODE=lra/auto) or as plain on/off pulses (gpio)

Runs as root (rfkill, ethtool, ip, dhcpcd, wg-quick and LED writes need it).
"""

import glob
import logging
import math
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

# --- Config -----------------------------------------------------------------


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _detect_target_user():
    """Account the other services run as (this agent runs as root).

    HEALTH_TARGET_USER wins; otherwise the User= of fleet-agent, then the owner
    of the install dir (deploy.sh chowns it to that account).
    """
    user = os.environ.get("HEALTH_TARGET_USER")
    if user:
        return user
    try:
        user = subprocess.run(
            ["systemctl", "show", "-p", "User", "--value", "fleet-agent.service"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        user = ""
    if not user or user == "root":
        try:
            user = Path(__file__).resolve().parent.parent.owner()
        except (OSError, KeyError):
            user = ""
    return user if user and user != "root" else "oldenlabs"


TARGET_USER = _detect_target_user()

# network
TARGET_SSID = os.environ.get("HEALTH_TARGET_SSID", "OldenWifi-Local")
WIFI_IFACE = "wlan0"
ETH_IFACE = "eth0"
NET_TICK = 30  # seconds between network checks
NET_START_DELAY = 30  # let the network settle after boot
WIFI_CHECK_INTERVAL = 180  # seconds between wifi reconnect checks
ETH_WIFI_GRACE = 600  # ethernet must be up this long before wifi is blocked
ETH_BOUNCE_INTERVAL = 150  # min seconds between eth0 down/up bounces
SYS_NET = Path("/sys/class/net")

# wireguard
WG_SERVER_IP = "10.10.1.1"
WG_INTERFACE = "wg0"
WG_CHECK_INTERVAL = 300

# led
LED_DIR = Path("/sys/class/leds")
PI_MODEL_FILE = Path("/proc/device-tree/model")

# cpu log
CPU_LOG_DIR = Path(os.environ.get("HEALTH_CPU_LOG_DIR", f"/home/{TARGET_USER}/data"))
CPU_LOG_INTERVAL = 60 * 60
CPU_FREQ_FILE = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")

# disk cleanup
BACKLOG_DIR = Path("/var/lib/technical-head/backlog")
UNSYNC_DIR = Path("/var/lib/technical-head/unsync")
DISK_THRESHOLD_HIGH = _env_int("DISK_THRESHOLD_HIGH", 85)
DISK_THRESHOLD_LOW = _env_int("DISK_THRESHOLD_LOW", 80)
DELETE_BATCH_SIZE = _env_int("DELETE_BATCH_SIZE", 60)
DISK_CHECK_INTERVAL = _env_int("DISK_CHECK_INTERVAL", 10)

# button + feedback (BCM numbering). Button wired GPIO -> GND by default
# (internal pull-up, pressed = 0). Feedback pin drives an LED for now, a
# vibration motor (through a transistor) later.
BUTTON_ENABLED = os.environ.get("BUTTON_ENABLED", "1") != "0"
BUTTON_GPIO = _env_int("BUTTON_GPIO", 22)
FEEDBACK_GPIO = _env_int("FEEDBACK_GPIO", 12)
BUTTON_ACTIVE_LOW = os.environ.get("BUTTON_ACTIVE_LOW", "1") != "0"
BUTTON_POLL = 0.02  # seconds between button reads
BUTTON_DEBOUNCE = max(float(os.environ.get("BUTTON_DEBOUNCE", "0.10")), 0.01)  # level must be stable this long; 0.05 lets hand-coupled noise through
BUTTON_COOLDOWN = 2.0  # min seconds between two accepted presses
# Stopping must be deliberate: while recording, the button has to be held this
# long (seconds). A short press then does nothing. 0 = old one-press toggle.
try:
    BUTTON_STOP_HOLD = max(float(os.environ.get("BUTTON_STOP_HOLD", "2.0")), 0.0)
except ValueError:
    BUTTON_STOP_HOLD = 2.0
# Holding this long (seconds) powers the Pi off (stops recording first).
# 0 = no power-off from the button.
try:
    BUTTON_POWEROFF_HOLD = max(float(os.environ.get("BUTTON_POWEROFF_HOLD", "5.0")), 0.0)
except ValueError:
    BUTTON_POWEROFF_HOLD = 5.0
RECORD_UNIT = "video-record.service"
SYS_GPIO = Path("/sys/class/gpio")
# Vibration timing: short about 150 ms, long about 600 ms, about 200 ms gap.
HAPTIC_SHORT_MS = max(_env_int("HAPTIC_SHORT_MS", 150), 20)
HAPTIC_LONG_MS = max(_env_int("HAPTIC_LONG_MS", 600), 50)
HAPTIC_GAP_MS = max(_env_int("HAPTIC_GAP_MS", 200), 50)


def spec_pattern(kinds):
    """On/off pattern (seconds) for a string of S (short) and L (long) pulses."""
    pulses = [(HAPTIC_SHORT_MS if k == "S" else HAPTIC_LONG_MS) / 1000.0 for k in kinds]
    gap = HAPTIC_GAP_MS / 1000.0
    return [(on, gap if i < len(pulses) - 1 else 0) for i, on in enumerate(pulses)]


# feedback patterns: list of (on seconds, off seconds)
PATTERN_READY = spec_pattern("L")          # device ready after boot
PATTERN_START = spec_pattern("S")          # recording started
PATTERN_STOP = spec_pattern("SS")          # recording stopped
PATTERN_ERROR = spec_pattern("SSS")        # error (e.g. recording failed to start)
PATTERN_HOTSPOT_LOST = spec_pattern("LL")  # hotspot connection lost
PATTERN_BATTERY_LOW = spec_pattern("LS")   # low battery, repeated every 5 minutes
PATTERN_POWEROFF = spec_pattern("LLL")     # shutting down
PATTERN_BATTERY_BACKUP = spec_pattern("LSL")  # running on the backup battery, every minute
PATTERN_BATTERY_MAIN = spec_pattern("SL")     # back on the main battery

# LRA haptic driver. Circuit: 3.3 V -> R1 47..100 ohm -> LRA -> AO3400A drain,
# source to GND, 1N5819 across the LRA, GPIO 12 -> 100 ohm -> gate, 10 k
# gate pull-down. The gate gets a square wave AT the LRA's resonance; the
# duty sets the strength. Needs hardware PWM on GPIO 12:
#   /boot/config.txt: dtoverlay=pwm,pin=12,func=4  (and dtparam=audio=off)
# FEEDBACK_MODE: auto = LRA when the PWM channel exists, else gpio pulses;
#                lra = LRA only; gpio = on/off pulses (LED, ERM motor).
FEEDBACK_MODE = os.environ.get("FEEDBACK_MODE", "auto").strip().lower()
LRA_FREQ_MIN_HZ = 50
LRA_FREQ_MAX_HZ = 500
LRA_FREQ_HZ = min(max(_env_int("LRA_FREQ_HZ", 183), LRA_FREQ_MIN_HZ), LRA_FREQ_MAX_HZ)
LRA_MAX_DUTY_PERMILLE = min(max(_env_int("LRA_MAX_DUTY_PERMILLE", 500), 1), 500)
PWM_CHIP = _env_int("PWM_CHIP", 0)
PWM_CHANNEL = _env_int("PWM_CHANNEL", 0)  # GPIO 12 = PWM0 channel 0
SYS_PWM = Path("/sys/class/pwm")

# Effects: (amplitude per mille, frequency offset from LRA_FREQ_HZ, ms).
# Amplitude 0 is a pause.
_RAMP = [-48, -32, -22, -15, -10, -6, -3]
_ALERT_PULSE = [(1000, 0, 50), (1000, -20, 50), (1000, 0, 50)]
LRA_EFFECTS = {
    "click": [(1000, 0, 15)],
    "tick": [(600, 0, 8)],
    "double_click": [(1000, 0, 15), (0, 0, 90), (1000, 0, 15)],
    "buzz": [(1000, 0, 400)],
    "ramp_up": [(1000, off, 50) for off in _RAMP] + [(1000, 0, 100)],
    "ramp_down": [(1000, 0, 100)] + [(1000, off, 50) for off in reversed(_RAMP)],
    "heartbeat": [(1000, 0, 40), (0, 0, 110), (1000, -25, 40), (0, 0, 600),
                  (1000, 0, 40), (0, 0, 110), (1000, -25, 40)],
    "alert": _ALERT_PULSE + [(0, 0, 100)] + _ALERT_PULSE + [(0, 0, 100)] + _ALERT_PULSE,
}


def _crescendo():
    """15 s, five 3 s phases that grow in strength and density."""
    steps = []
    phases = [  # amp from, amp to, on ms, off ms, frequency offsets cycled
        (150, 300, 60, 240, [0]),            # 0-3 s   soft ticks
        (300, 500, 120, 180, [0]),           # 3-6 s   taps
        (500, 700, 150, 100, [0, -25]),      # 6-9 s   heartbeat-like
        (700, 900, 100, 25, [0, -20]),       # 9-12 s  warble
        (1000, 1000, 100, 0, _RAMP + [0, 0, 0]),  # 12-15 s full, gliding up to resonance
    ]
    for amp_from, amp_to, on_ms, off_ms, offsets in phases:
        n = 3000 // (on_ms + off_ms)
        for k in range(n):
            steps.append((amp_from + (amp_to - amp_from) * k // max(1, n - 1), offsets[k % len(offsets)], on_ms))
            if off_ms:
                steps.append((0, 0, off_ms))
    return steps


LRA_EFFECTS["crescendo"] = _crescendo()

# Wearer feedback uses >= 200 ms full-strength pulses: the short effects above
# are too weak to notice on the head mount.
_P = (1000, 0, 200)  # one 200 ms pulse
LRA_EFFECTS["ready"] = [_P]                                    # one short
LRA_EFFECTS["rec_start"] = [(1000, 0, 600)]                   # one long
LRA_EFFECTS["rec_stop"] = [_P, (0, 0, 200), _P]                # two short
LRA_EFFECTS["power_off"] = [(1000, 0, 400), (0, 0, 200)] * 2 + [(1000, 0, 400)]  # 3 long
LRA_EFFECTS["battery_low"] = [_P, (0, 0, 150), _P, (0, 0, 150), _P, (0, 0, 800),
                              _P, (0, 0, 150), _P, (0, 0, 150), _P]  # 3 short, twice



def _spec_steps(pattern):
    steps = []
    for on_s, off_s in pattern:
        steps.append((1000, 0, int(on_s * 1000)))
        if off_s:
            steps.append((0, 0, int(off_s * 1000)))
    return steps


# Feedback patterns as LRA effects (full strength at the resonance)
LRA_EFFECTS["mvp_ready"] = _spec_steps(PATTERN_READY)
LRA_EFFECTS["mvp_start"] = _spec_steps(PATTERN_START)
LRA_EFFECTS["mvp_stop"] = _spec_steps(PATTERN_STOP)
LRA_EFFECTS["mvp_error"] = _spec_steps(PATTERN_ERROR)
LRA_EFFECTS["mvp_hotspot_lost"] = _spec_steps(PATTERN_HOTSPOT_LOST)
LRA_EFFECTS["mvp_battery_low"] = _spec_steps(PATTERN_BATTERY_LOW)
LRA_EFFECTS["mvp_shutdown"] = _spec_steps(PATTERN_POWEROFF)
LRA_EFFECTS["mvp_battery_backup"] = _spec_steps(PATTERN_BATTERY_BACKUP)
LRA_EFFECTS["mvp_battery_main"] = _spec_steps(PATTERN_BATTERY_MAIN)

# Which effect each feedback event plays in LRA mode (override in .env).
# Older .env files may still name rec_start, rec_stop, battery_low or ready.
HAPTIC_READY = os.environ.get("HAPTIC_READY", "mvp_ready")
HAPTIC_START = os.environ.get("HAPTIC_START", "mvp_start")
HAPTIC_STOP = os.environ.get("HAPTIC_STOP", "mvp_stop")
HAPTIC_ERROR = os.environ.get("HAPTIC_ERROR", "mvp_error")
HAPTIC_HOTSPOT_LOST = os.environ.get("HAPTIC_HOTSPOT_LOST", "mvp_hotspot_lost")
HAPTIC_BATTERY_LOW = os.environ.get("HAPTIC_BATTERY_LOW", "mvp_battery_low")
HAPTIC_POWEROFF = os.environ.get("HAPTIC_POWEROFF", "mvp_shutdown")
HAPTIC_BATTERY_BACKUP = os.environ.get("HAPTIC_BATTERY_BACKUP", "mvp_battery_backup")
HAPTIC_BATTERY_MAIN = os.environ.get("HAPTIC_BATTERY_MAIN", "mvp_battery_main")

# --- Second button (power), RGB status LED, status monitor -----------------
# Everything below stays off until the pins are set in /etc/technical-head/.env.


def _env_pin(name):
    """BCM pin number from .env, or None when unset/empty."""
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _env_float(name, default):
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return default


# Button 2 = power. GPIO 3 is the only pin that also wakes a halted Pi (pull it
# to GND), so it is the natural choice; it has a fixed 1.8 k pull-up (I2C SCL).
BUTTON2_GPIO = _env_pin("BUTTON2_GPIO")
BUTTON2_ACTIVE_LOW = os.environ.get("BUTTON2_ACTIVE_LOW", "1") != "0"
BUTTON2_HOLD = max(_env_float("BUTTON2_HOLD", 2.0), 0.1)  # hold to shut down
# With a power button, button 1 only starts/stops recording (no power-off hold)
if BUTTON2_GPIO is not None and "BUTTON_POWEROFF_HOLD" not in os.environ:
    BUTTON_POWEROFF_HOLD = 0.0

# RGB LED, one GPIO per colour. LED_ACTIVE_LOW=1 for a common-anode LED.
LED_R_GPIO = _env_pin("LED_R_GPIO")
LED_G_GPIO = _env_pin("LED_G_GPIO")
LED_B_GPIO = _env_pin("LED_B_GPIO")
LED_ACTIVE_LOW = os.environ.get("LED_ACTIVE_LOW", "0") != "0"

# Status inputs
HOTSPOT_SSID = os.environ.get("THC_HOTSPOT_SSID", "").strip()  # empty = any Wi-Fi counts
BOOT_TIMEOUT = _env_float("THC_BOOT_TIMEOUT", 90.0)  # booting -> not connected after this
STATUS_TICK = 1.0  # seconds between status evaluations
NET_STATUS_INTERVAL = 5.0  # seconds between Wi-Fi checks
HOTSPOT_LOST_AFTER = 2  # consecutive failed Wi-Fi checks before "connection lost"
ERROR_DIR = Path(os.environ.get("THC_ERROR_DIR", "/dev/shm/thc"))  # flags from record.sh


def uptime_seconds():
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return float("inf")
STORAGE_DIR = Path("/var/lib/technical-head")
STORAGE_FULL_PERCENT = _env_int("THC_STORAGE_FULL_PERCENT", 95)
# Battery: a shell command that prints the charge in percent (fuel gauge, ADC).
# Empty = no battery reading.
BATTERY_CMD = os.environ.get("BATTERY_CMD", "").strip()
BATTERY_LOW_PERCENT = _env_int("BATTERY_LOW_PERCENT", 15)
BATTERY_CHECK_INTERVAL = 30.0
# Last reading for fleet-agent /api/status (shown in the console). percent is
# null until a battery reader is set in BATTERY_CMD.
BATTERY_FILE = Path(os.environ.get("THC_BATTERY_FILE", "/dev/shm/thc/battery.json"))
BATTERY_REMIND_INTERVAL = 300.0  # repeat the low battery vibration every 5 min
# Main or backup battery: one GPIO input from the power board.
# BATTERY_MAIN_LEVEL (1 = HIGH) means "on the main battery", the other level
# means "on the backup". Add a pull-down for the pin in /boot/config.txt
# (gpio=<pin>=ip,pd) so a broken wire reads as backup (false alarm, not a miss).
# Empty BATTERY_GPIO = no battery signal (console shows "not connected yet").
BATTERY_GPIO = _env_pin("BATTERY_GPIO")
BATTERY_MAIN_LEVEL = 0 if os.environ.get("BATTERY_MAIN_LEVEL", "1").strip() == "0" else 1
BATTERY_STABLE_S = _env_float("BATTERY_STABLE_S", 0.5)       # a change counts once stable this long
BATTERY_BACKUP_REPEAT_S = _env_float("BATTERY_BACKUP_REPEAT_S", 60.0)  # repeat the backup vibration
# While on the backup, uploads pause to save power (upload.sh checks this flag)
BATTERY_BACKUP_FLAG = Path(os.environ.get("THC_BATTERY_BACKUP_FLAG", "/dev/shm/thc/on_backup_battery"))
# A button start/stop already vibrated; the monitor skips the same transition
BUTTON_ECHO_WINDOW = 15.0
# Button power-off tells the local server first, so its offline alarm stays quiet:
# fleet-agent shows the flag in /api/status and writes SHUTDOWN_SEEN once the
# server's watcher (head-alert, ?watcher=1) has read it. We wait for that, at most
# SHUTDOWN_ACK_S, before powering off.
SHUTDOWN_FLAG = Path(os.environ.get("THC_SHUTDOWN_FLAG", "/dev/shm/thc/shutting_down"))
SHUTDOWN_SEEN = Path(os.environ.get("THC_SHUTDOWN_SEEN", "/dev/shm/thc/shutdown_seen"))
SHUTDOWN_ACK_S = _env_float("SHUTDOWN_ACK_S", 15.0)

log = logging.getLogger("health-agent")
stop_event = threading.Event()


# --- Helpers ----------------------------------------------------------------


def run(cmd, timeout=30):
    """Run a command, return (returncode, stdout). Never raises on failure."""
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
        return proc.returncode, proc.stdout
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("command %s failed: %s", cmd, exc)
        return 1, ""


def read_text(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


# --- LED --------------------------------------------------------------------


# ONBOARD_LED=on keeps the Pi's green ACT LED lit while the Pi runs (it goes dark when
# power is lost, handy in power tests). Default off: LEDs disabled to save power and light.
ONBOARD_LED = os.environ.get("ONBOARD_LED", "off").strip().lower()


def disable_leds():
    time.sleep(1)  # sysfs LED interface may not be writable right at boot
    if ONBOARD_LED in ("on", "1", "yes"):
        try:
            (LED_DIR / "ACT" / "trigger").write_text("default-on")
            log.info("ACT LED on while running (ONBOARD_LED=on)")
        except OSError as exc:
            log.warning("cannot turn on ACT LED: %s", exc)
        return
    leds = ["ACT"]
    # PWR LED (red) exists on Pi 4 only. Pi Zero 2W has none.
    if "Raspberry Pi 4" in (read_text(PI_MODEL_FILE) or ""):
        leds.append("PWR")
    for led in leds:
        try:
            (LED_DIR / led / "brightness").write_text("0")
            log.info("%s LED disabled", led)
        except OSError as exc:
            log.warning("cannot disable %s LED: %s", led, exc)


# --- Network (wifi / ethernet) ----------------------------------------------


def eth_exists():
    return (SYS_NET / ETH_IFACE).is_dir()


def eth_has_link_and_ip():
    rc, out = run(["ip", "link", "show", ETH_IFACE])
    if rc != 0 or "state UP" not in out:
        return False
    rc, out = run(["ip", "-4", "addr", "show", ETH_IFACE])
    return rc == 0 and "inet " in out


def wifi_blocked():
    rc, out = run(["rfkill", "list", "wifi"])
    return rc == 0 and "Soft blocked: yes" in out


def current_ssid():
    """Connected SSID, "" when not connected, None when iw fails."""
    rc, out = run(["iw", "dev", WIFI_IFACE, "link"])
    if rc != 0:
        return None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("SSID:"):
            return line[len("SSID:"):].strip()
    return ""


def target_ssid_in_range():
    rc, out = run(["iw", "dev", WIFI_IFACE, "scan"], timeout=60)
    if rc != 0:
        return False
    return any(line.strip() == f"SSID: {TARGET_SSID}" for line in out.splitlines())


def wifi_reconnect_check():
    """Restart dhcpcd when wifi is down or on the wrong SSID with the target in range."""
    ssid = current_ssid()
    if ssid is None:
        log.info("cannot query %s, skipping wifi check", WIFI_IFACE)
        return
    if ssid == TARGET_SSID:
        return
    if not ssid:
        log.info("no wifi connection, restarting dhcpcd")
        run(["systemctl", "restart", "dhcpcd"])
    elif target_ssid_in_range():
        log.info("found %s, restarting dhcpcd to reconnect", TARGET_SSID)
        run(["systemctl", "restart", "dhcpcd"])
    else:
        log.info("%s not in range, keeping %s", TARGET_SSID, ssid)


def eth_setup():
    """One-off setup when the device has an eth0 port."""
    run(["rfkill", "unblock", "wifi"])
    run(["systemctl", "restart", "wpa_supplicant.service"])
    # May cause issues if the upstream switch is limited to a different speed.
    run(["ethtool", "-s", ETH_IFACE, "speed", "100", "duplex", "full", "autoneg", "off"])


def bounce_eth():
    run(["ip", "link", "set", ETH_IFACE, "down"])
    time.sleep(2)
    run(["ip", "link", "set", ETH_IFACE, "up"])


class NetworkPolicy:
    """
    Ethernet up with an IP for ETH_WIFI_GRACE seconds -> block wifi.
    Ethernet down -> unblock wifi, bounce eth0, keep wifi connected to TARGET_SSID.
    No eth0 port -> wifi only, just the reconnect check.
    """

    def __init__(self):
        self.started = False
        self.has_eth = False
        self.eth_up_since = None
        self.last_bounce = 0.0
        self.last_wifi_check = 0.0

    def start(self):
        self.started = True
        self.has_eth = eth_exists()
        if self.has_eth:
            eth_setup()
        else:
            log.info("no %s, wifi-only mode", ETH_IFACE)

    def tick(self, now=None):
        if not self.started:
            self.start()
        now = time.monotonic() if now is None else now

        if self.has_eth and eth_has_link_and_ip():
            if self.eth_up_since is None:
                self.eth_up_since = now
                log.info("ethernet is up")
            if now - self.eth_up_since >= ETH_WIFI_GRACE and not wifi_blocked():
                log.info("ethernet stable, disabling wifi")
                run(["rfkill", "block", "wifi"])
            return

        if self.eth_up_since is not None:
            log.info("ethernet lost")
            self.eth_up_since = None

        if self.has_eth:
            if wifi_blocked():
                log.info("ethernet down, re-enabling wifi")
                run(["rfkill", "unblock", "wifi"])
            if now - self.last_bounce >= ETH_BOUNCE_INTERVAL:
                self.last_bounce = now
                bounce_eth()

        if now - self.last_wifi_check >= WIFI_CHECK_INTERVAL:
            self.last_wifi_check = now
            if not wifi_blocked():
                wifi_reconnect_check()


# --- WireGuard --------------------------------------------------------------


def wireguard_check():
    rc, _ = run(["ping", "-c", "1", "-W", "5", WG_SERVER_IP], timeout=15)
    if rc == 0:
        return True
    log.warning("cannot ping %s, restarting %s", WG_SERVER_IP, WG_INTERFACE)
    run(["wg-quick", "down", WG_INTERFACE])
    run(["systemctl", "restart", f"wg-quick@{WG_INTERFACE}.service"])
    return False


# --- CPU health log ---------------------------------------------------------


def get_cpu_frequency():
    raw = read_text(CPU_FREQ_FILE)
    return f"{int(raw) / 1000} MHz" if raw else "unavailable"


def get_cpu_utilization():
    _, out = run(["top", "-bn1"])
    for line in out.splitlines():
        if "Cpu(s)" in line:
            parts = line.split()
            if len(parts) > 1:
                return f"{parts[1]}%"
    return "unavailable"


def vcgencmd(*args):
    rc, out = run(["vcgencmd", *args])
    return out.strip() if rc == 0 and out.strip() else "unavailable"


def get_cpu_temperature():
    # vcgencmd gives text like: temp=63.4'C
    raw = vcgencmd("measure_temp")
    try:
        return float(raw.split("=")[1].strip("'C"))
    except (IndexError, ValueError):
        return raw


def get_memory_usage():
    _, out = run(["free", "-m"])
    lines = out.strip().splitlines()
    if len(lines) >= 2:
        mem = lines[1].split()
        if len(mem) >= 7:
            total, used, free, cache = (int(mem[i]) for i in (1, 2, 3, 5))
            if total > 0:
                swap_percent = 0.0
                if len(lines) >= 3:
                    swap = lines[2].split()
                    if len(swap) >= 3 and int(swap[1]) > 0:
                        swap_percent = round(int(swap[2]) / int(swap[1]) * 100, 1)
                return (
                    f"Used: {round(used / total * 100, 1)}%, "
                    f"Free: {round(free / total * 100, 1)}%, "
                    f"Cache: {round(cache / total * 100, 1)}%, Swap: {swap_percent}%"
                )
    return "Memory info unavailable"


def build_cpu_message():
    now = datetime.now().strftime("%Y-%m-%d-%H:%M:%S")
    return (
        f"{now}, CPU Frequency: {get_cpu_frequency()}, "
        f"CPU Utilization: {get_cpu_utilization()}, "
        f"CPU Temperature: {get_cpu_temperature()}, "
        f"Throttled: {vcgencmd('get_throttled')}, "
        f"RPi0 Voltage: {vcgencmd('measure_volts')}, "
        f"Memory Usage: {get_memory_usage()}"
    )


def make_cpu_logger():
    CPU_LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        shutil.chown(CPU_LOG_DIR, user=TARGET_USER)
    except (LookupError, OSError):
        pass
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    handler = RotatingFileHandler(
        CPU_LOG_DIR / f"cpu_info_log_{stamp}.log", maxBytes=1_000_000, backupCount=5
    )
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger("health-agent.cpu")
    logger.propagate = False
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return logger


# --- Disk cleanup -----------------------------------------------------------


def disk_percent(path):
    """Used percentage as df reports it (rounded up)."""
    st = os.statvfs(path)
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    total = used + avail
    return math.ceil(used * 100 / total) if total else 0


def list_video_files(device_uuid):
    files = []
    for d in (BACKLOG_DIR, UNSYNC_DIR):
        files.extend(glob.glob(os.path.join(d, f"{device_uuid}_video_*.mp4")))
    # file name starts with a timestamp, so sorting by name is oldest first
    return sorted(files, key=os.path.basename)


def disk_cleanup(device_uuid=None):
    """Delete oldest videos from backlog/unsync once disk >= HIGH until below LOW."""
    device_uuid = device_uuid or os.environ.get("DEVICE_UUID")
    if not device_uuid:
        log.error("DEVICE_UUID not set, disk cleanup skipped")
        return 0
    if not BACKLOG_DIR.is_dir():
        return 0

    pct = disk_percent(BACKLOG_DIR)
    if pct < DISK_THRESHOLD_HIGH:
        return 0

    log.warning("disk %s%% full, deleting oldest backlog/unsync files", pct)
    files = list_video_files(device_uuid)
    deleted = 0
    idx = 0
    while pct >= DISK_THRESHOLD_LOW and idx < len(files):
        batch = files[idx: idx + DELETE_BATCH_SIZE]
        log.info(
            "deleting %d file(s): %s -> %s",
            len(batch), os.path.basename(batch[0]), os.path.basename(batch[-1]),
        )
        for f in batch:
            try:
                os.remove(f)
                deleted += 1
            except FileNotFoundError:
                pass
            except OSError as exc:
                log.warning("cannot delete %s: %s", f, exc)
        idx += len(batch)
        pct = disk_percent(BACKLOG_DIR)
        log.info("disk now at %s%%", pct)
    return deleted


# --- Button + feedback (GPIO) -----------------------------------------------


def gpio_base(root=SYS_GPIO):
    """sysfs number of BCM GPIO 0. It is 0 on older kernels, 512 on 6.6+."""
    for chip in sorted(root.glob("gpiochip*")):
        label = read_text(chip / "label") or ""
        if label.startswith(("pinctrl-bcm", "pinctrl-rp1")):
            return int(read_text(chip / "base") or 0)
    return 0


def set_pull(bcm, pull):
    """Set the internal pull resistor ("pu", "pd", "pn"). sysfs cannot do this.

    Uses pinctrl (Bookworm) or raspi-gpio (Bullseye). The gpio= lines that
    deploy.sh writes to config.txt set the same thing at boot.
    """
    for cmd in (["pinctrl", "set", str(bcm), "ip", pull],
                ["raspi-gpio", "set", str(bcm), "ip", pull]):
        if shutil.which(cmd[0]) and run(cmd, timeout=10)[0] == 0:
            return True
    log.warning("cannot set pull %s on GPIO%s, relying on config.txt", pull, bcm)
    return False


class SysfsGpio:
    """One GPIO line through /sys/class/gpio (no third-party libraries)."""

    def __init__(self, bcm, base=0, root=SYS_GPIO):
        self.bcm = bcm
        self.root = root
        self.path = root / f"gpio{base + bcm}"
        self.number = base + bcm

    def setup(self, direction):
        """direction: "in", or "low"/"high" for an output with that initial level."""
        if not self.path.is_dir():
            try:
                (self.root / "export").write_text(str(self.number))
            except OSError as exc:
                if not self.path.is_dir():
                    raise OSError(f"cannot export GPIO{self.bcm}: {exc}") from exc
        # udev may need a moment to create the files after export
        for _ in range(50):
            try:
                (self.path / "direction").write_text(direction)
                return
            except OSError:
                time.sleep(0.02)
        (self.path / "direction").write_text(direction)

    def read(self):
        return int((self.path / "value").read_text().strip() or 0)

    def write(self, level):
        (self.path / "value").write_text("1" if level else "0")


class Feedback:
    """Plays on/off pulse patterns on an output pin, one pattern at a time."""

    def __init__(self, pin):
        self.pin = pin
        self.lock = threading.Lock()

    def _play(self, pattern):
        with self.lock:
            try:
                for on_s, off_s in pattern:
                    self.pin.write(1)
                    time.sleep(on_s)
                    self.pin.write(0)
                    time.sleep(off_s)
            except OSError as exc:
                log.warning("feedback GPIO%s write failed: %s", self.pin.bcm, exc)

    def play(self, pattern, wait=False):
        if wait:
            self._play(pattern)
        else:
            threading.Thread(target=self._play, args=(pattern,), daemon=True).start()

    def off(self):
        try:
            self.pin.write(0)
        except OSError:
            pass


def lra_duty(amplitude_permille, max_duty_permille=500):
    """PWM duty (0..0.5) for an LRA amplitude, port of lra_drive_duty_ticks.

    One low-side switch gives a pulse train; only its fundamental, which is
    proportional to sin(pi * duty), excites the resonance. Solving
    A * sin(pi * Dmax) = sin(pi * D) makes the amplitude linear in drive
    strength, with Dmax (max_duty_permille) as full scale.
    """
    amplitude = min(max(amplitude_permille, 0), 1000) / 1000.0
    max_duty = min(max(max_duty_permille, 0), 500) / 1000.0
    if amplitude == 0 or max_duty == 0:
        return 0.0
    target = min(amplitude * math.sin(math.pi * max_duty), 1.0)
    return min(math.asin(target) / math.pi, max_duty)


def lra_offset_hz(base_hz, offset_hz):
    return min(max(base_hz + offset_hz, LRA_FREQ_MIN_HZ), LRA_FREQ_MAX_HZ)


class SysfsPwm:
    """One hardware PWM channel through /sys/class/pwm (no third-party libraries)."""

    def __init__(self, chip=0, channel=0, root=SYS_PWM):
        self.chip_path = root / f"pwmchip{chip}"
        self.path = self.chip_path / f"pwm{channel}"
        self.channel = channel
        self.period_ns = 0
        self.duty_ns = 0

    def available(self):
        return self.chip_path.is_dir()

    def _write(self, name, value):
        (self.path / name).write_text(str(value))

    def setup(self, frequency_hz):
        if not self.available():
            raise OSError(f"{self.chip_path} missing (dtoverlay=pwm not loaded?)")
        if not self.path.is_dir():
            try:
                (self.chip_path / "export").write_text(str(self.channel))
            except OSError as exc:
                if not self.path.is_dir():
                    raise OSError(f"cannot export {self.path}: {exc}") from exc
        # udev may need a moment to make the files writable after export
        for _ in range(50):
            try:
                self._write("enable", 0)
                break
            except OSError:
                time.sleep(0.02)
        try:
            self.period_ns = int((self.path / "period").read_text().strip() or 0)
        except (OSError, ValueError):
            self.period_ns = 0
        self.duty_ns = -1  # unknown: force the next write
        self.set_frequency(frequency_hz)
        self.set_duty(0.0)

    def set_frequency(self, frequency_hz):
        period = int(round(1e9 / frequency_hz))
        if period == self.period_ns:
            return
        # the kernel rejects a period below the current duty: zero it first
        if self.duty_ns != 0 and self.period_ns:
            self._write("duty_cycle", 0)
            self.duty_ns = 0
        self._write("period", period)
        self.period_ns = period

    def set_duty(self, fraction):
        duty = int(round(min(max(fraction, 0.0), 1.0) * self.period_ns))
        if duty != self.duty_ns:
            self._write("duty_cycle", duty)
            self.duty_ns = duty

    def enable(self, on):
        self._write("enable", 1 if on else 0)

    def sync(self):
        """Re-read period/duty: another process (the haptic CLI) may have changed them."""
        try:
            self.period_ns = int((self.path / "period").read_text().strip() or 0)
            self.duty_ns = int((self.path / "duty_cycle").read_text().strip() or 0)
        except (OSError, ValueError):
            self.period_ns, self.duty_ns = 0, -1


class LraFeedback:
    """Plays LRA effects on a PWM channel. A new effect replaces the playing one.

    Same play/off interface as Feedback, so the button code does not care
    which one it has. play() takes an effect name, a step list, or one of the
    on/off PATTERN_* lists (mapped to its HAPTIC_* effect; any other on/off
    list plays as full-strength bursts at the resonance).
    """

    def __init__(self, pwm, frequency_hz=LRA_FREQ_HZ,
                 max_duty_permille=LRA_MAX_DUTY_PERMILLE):
        self.pwm = pwm
        self.frequency_hz = frequency_hz
        self.max_duty_permille = max_duty_permille
        self.lock = threading.Lock()
        self.current = None  # cancel Event of the playing effect

    def setup(self):
        self.pwm.setup(self.frequency_hz)
        self.pwm.enable(True)

    def steps_for(self, effect):
        if isinstance(effect, str):
            if effect not in LRA_EFFECTS:
                raise ValueError(f"unknown effect {effect!r}")
            return LRA_EFFECTS[effect]
        for pattern, name in ((PATTERN_READY, HAPTIC_READY), (PATTERN_START, HAPTIC_START),
                              (PATTERN_STOP, HAPTIC_STOP), (PATTERN_ERROR, HAPTIC_ERROR),
                              (PATTERN_HOTSPOT_LOST, HAPTIC_HOTSPOT_LOST),
                              (PATTERN_BATTERY_LOW, HAPTIC_BATTERY_LOW),
                              (PATTERN_POWEROFF, HAPTIC_POWEROFF),
                              (PATTERN_BATTERY_BACKUP, HAPTIC_BATTERY_BACKUP),
                              (PATTERN_BATTERY_MAIN, HAPTIC_BATTERY_MAIN)):
            if effect is pattern and name in LRA_EFFECTS:
                return LRA_EFFECTS[name]
        steps = list(effect)
        if steps and len(steps[0]) == 2:  # (on s, off s) pulses
            converted = []
            for on_s, off_s in steps:
                converted.append((1000, 0, int(on_s * 1000)))
                if off_s:
                    converted.append((0, 0, int(off_s * 1000)))
            return converted
        return steps

    def _apply(self, amplitude_permille, offset_hz):
        if amplitude_permille > 0:
            # frequency before duty, so a burst never starts at the old pitch
            self.pwm.set_frequency(lra_offset_hz(self.frequency_hz, offset_hz))
        self.pwm.set_duty(lra_duty(amplitude_permille, self.max_duty_permille))

    def _idle(self):
        self.pwm.set_duty(0.0)
        self.pwm.set_frequency(self.frequency_hz)

    def _play(self, steps, cancel):
        try:
            with self.lock:
                if cancel.is_set():
                    return
                self.pwm.sync()
                self.pwm.enable(True)
            for amplitude, offset_hz, ms in steps:
                with self.lock:
                    if cancel.is_set():
                        return
                    self._apply(amplitude, offset_hz)
                if cancel.wait(ms / 1000.0):
                    return
        except OSError as exc:
            log.warning("haptic PWM write failed: %s", exc)
        finally:
            with self.lock:
                if self.current is cancel:
                    self.current = None
                    try:
                        self._idle()
                    except OSError as exc:
                        log.warning("haptic PWM idle failed: %s", exc)

    def play(self, effect, wait=False):
        steps = self.steps_for(effect)
        cancel = threading.Event()
        with self.lock:
            if self.current is not None:
                self.current.set()
            self.current = cancel
        if wait:
            self._play(steps, cancel)
        else:
            threading.Thread(target=self._play, args=(steps, cancel), daemon=True).start()

    def vibrate(self, amplitude_permille, seconds, wait=True):
        self.play([(amplitude_permille, 0, int(seconds * 1000))], wait=wait)

    def off(self):
        with self.lock:
            if self.current is not None:
                self.current.set()
                self.current = None
            try:
                self._idle()
                self.pwm.enable(False)
            except OSError:
                pass


def make_feedback(base):
    """LRA (hardware PWM) or plain GPIO feedback on FEEDBACK_GPIO, per FEEDBACK_MODE."""
    if FEEDBACK_MODE in ("lra", "auto"):
        pwm = SysfsPwm(PWM_CHIP, PWM_CHANNEL)
        if pwm.available():
            fb = LraFeedback(pwm)
            fb.setup()
            log.info("feedback: LRA on pwmchip%s/pwm%s, %s Hz, max duty %s per mille",
                     PWM_CHIP, PWM_CHANNEL, LRA_FREQ_HZ, LRA_MAX_DUTY_PERMILLE)
            return fb
        if FEEDBACK_MODE == "lra":
            raise OSError(f"FEEDBACK_MODE=lra but {pwm.chip_path} is missing "
                          "(add dtoverlay=pwm,pin=12,func=4 to config.txt)")
        log.info("feedback: no PWM channel, using on/off pulses on GPIO%s", FEEDBACK_GPIO)
    out = SysfsGpio(FEEDBACK_GPIO, base)
    out.setup("low")
    return Feedback(out)


# action ("start"/"stop") -> monotonic time of the last button press doing it
LAST_BUTTON_ACTION = {}
STATUS = None  # the running StatusMonitor (set by control_loop)


def record_state():
    _, out = run(["systemctl", "is-active", RECORD_UNIT], timeout=10)
    return out.strip() or "unknown"


def toggle_recording(feedback):
    """Start video-record when it is stopped, stop it when it runs."""
    state = record_state()
    if state == "deactivating":
        log.info("button: %s is stopping, press ignored", RECORD_UNIT)
        feedback.play(PATTERN_ERROR)
        return
    action = "stop" if state in ("active", "activating", "reloading") else "start"
    log.info("button: %s %s (was %s)", action, RECORD_UNIT, state)
    LAST_BUTTON_ACTION[action] = time.monotonic()
    feedback.play(PATTERN_STOP if action == "stop" else PATTERN_START)
    rc, _ = run(["systemctl", action, RECORD_UNIT], timeout=90)
    if rc != 0:
        log.warning("button: systemctl %s %s failed (rc=%s)", action, RECORD_UNIT, rc)
        feedback.play(PATTERN_ERROR)


def is_recording(state):
    return state in ("active", "activating", "reloading")


def press_recording(feedback):
    """Short press (released before any hold): start when stopped, else nothing."""
    state = record_state()
    if is_recording(state):
        log.info("button: short press while recording ignored, hold %.1f s to stop",
                 BUTTON_STOP_HOLD)
        return False
    toggle_recording(feedback)
    return True


def hold_recording(feedback):
    """Hold BUTTON_STOP_HOLD: stop when recording."""
    if is_recording(record_state()):
        toggle_recording(feedback)


def announce_shutdown(flag=None, seen=None):
    """Raise the shutting-down flag for fleet-agent and clear an old ack."""
    flag, seen = flag or SHUTDOWN_FLAG, seen or SHUTDOWN_SEEN
    try:
        flag.parent.mkdir(parents=True, exist_ok=True)
        seen.unlink(missing_ok=True)
        flag.write_text(str(time.time()))
    except OSError as exc:
        log.error("cannot write the shutdown flag: %s", exc)


def wait_shutdown_ack(timeout=None, seen=None, clock=time.monotonic, sleep=time.sleep):
    """True once the server's watcher has seen the flag, False after timeout."""
    timeout = SHUTDOWN_ACK_S if timeout is None else timeout
    seen = seen or SHUTDOWN_SEEN
    end = clock() + timeout
    while True:
        if seen.exists():
            return True
        if clock() >= end:
            return False
        sleep(0.5)


def hold_poweroff(feedback):
    """Hold BUTTON_POWEROFF_HOLD: stop recording (closes the open segment), sync, power off."""
    log.warning("button: power-off requested")
    announce_shutdown()
    if STATUS is not None:
        STATUS.shutting_down()
    feedback.play(PATTERN_POWEROFF, wait=True)
    if is_recording(record_state()):
        run(["systemctl", "stop", RECORD_UNIT], timeout=90)
    run(["sync"], timeout=60)
    t0 = time.monotonic()
    if wait_shutdown_ack():
        log.info("power-off: the local server knows (%.1f s)", time.monotonic() - t0)
    else:
        log.warning("power-off: no answer from the local server in %.0f s, going on", SHUTDOWN_ACK_S)
    # poweroff first: setting stop_event lets the main thread exit, and this
    # daemon thread would die before systemctl ran; systemd would then restart
    # health-agent and the Pi would stay on.
    rc, _ = run(["systemctl", "poweroff"], timeout=30)
    if rc != 0:
        # Stay alive and say so: 3 short (error), so nobody flips the power
        # switch thinking the Pi is off (that would sound the offline alarm).
        log.error("power-off: systemctl poweroff failed (rc=%s), staying on", rc)
        try:
            SHUTDOWN_FLAG.unlink(missing_ok=True)
        except OSError:
            pass
        if STATUS is not None:
            STATUS.shutdown = False
        feedback.play(PATTERN_ERROR, wait=True)
        return
    stop_event.set()


class ButtonController:
    """Debounces the button.

    Without holds: on_press fires on the press edge (one-press toggle).
    With holds [(seconds, fn), ...]: each fn fires once when the button has
    stayed down that long; on_press fires on release only if no hold fired.
    BUTTON_COOLDOWN applies between accepted taps only: a hold is deliberate
    and always counts (start, then hold right away to stop, works), and a tap
    that on_press ignored (returns False) does not restart the cooldown.
    """

    def __init__(self, button, on_press, active_low=True, clock=time.monotonic,
                 holds=None):
        self.button = button
        self.on_press = on_press
        self.holds = sorted(holds or [], key=lambda h: h[0])
        self.active_low = active_low
        self.clock = clock
        self.raw = False
        self.raw_since = clock()
        self.stable = False
        self.pressed_since = 0.0
        self.next_hold = 0
        self.press_valid = False
        self.last_press = float("-inf")
        self.last_poll = None

    # A gap between two polls longer than this means an action blocked the
    # loop (systemctl stop takes ~3 s); the button was not watched meanwhile.
    POLL_GAP = 0.3

    def poll(self):
        level = self.button.read()
        pressed = level == (0 if self.active_low else 1)
        now = self.clock()
        gap = None if self.last_poll is None else now - self.last_poll
        self.last_poll = now
        if gap is not None and gap > self.POLL_GAP and self.stable:
            # Do not count unwatched time toward the next hold: continue from
            # the last hold that fired (5 s power-off = 3 more observed seconds
            # after the 2 s stop), so a release during the block is seen first.
            done = self.holds[self.next_hold - 1][0] if self.next_hold else 0.0
            self.pressed_since = now - done
        if pressed != self.raw:
            self.raw = pressed
            self.raw_since = now
            return
        if self.stable and pressed and self.next_hold < len(self.holds):
            hold_s, fn = self.holds[self.next_hold]
            if now - self.pressed_since >= hold_s:
                self.next_hold += 1
                self.last_press = now
                fn()
                return
        if pressed == self.stable or now - self.raw_since < BUTTON_DEBOUNCE:
            return
        self.stable = pressed
        if pressed:
            self.pressed_since = self.raw_since
            self.next_hold = 0
            self.press_valid = now - self.last_press >= BUTTON_COOLDOWN
            if not self.holds and self.press_valid:
                self.last_press = now
                self.on_press()
            return
        # released
        if self.holds and self.press_valid and self.next_hold == 0:
            if self.on_press() is not False:
                self.last_press = now
        self.press_valid = False


class NullLed:
    """Stands in for the RGB LED while its pins are not configured."""

    def show(self, color, blink=None):
        pass

    def off(self):
        pass


class RgbLed:
    """RGB status LED on three GPIOs, driven by its own thread.

    show(color, blink): color is (r, g, b) with levels 0..1; a level between 0
    and 1 is software PWM at 100 Hz (orange = full red + dim green).
    blink: None = solid, "slow" = 1 Hz, "fast" = 4 Hz.
    """

    COLORS = {
        "off": (0, 0, 0),
        "blue": (0, 0, 1),
        "green": (0, 1, 0),
        "red": (1, 0, 0),
        "yellow": (1, 1, 0),
        "orange": (1, 0.25, 0),
        "white": (1, 1, 1),
    }
    BLINK_PERIOD = {"slow": 1.0, "fast": 0.25}
    PWM_PERIOD = 0.01

    def __init__(self, pins, active_low=False, clock=time.monotonic):
        self.pins = pins  # [r, g, b] SysfsGpio
        self.active_low = active_low
        self.clock = clock
        self.color = (0, 0, 0)
        self.blink = None
        self.lock = threading.Lock()
        self.levels = [None, None, None]
        self.thread = None

    def setup(self):
        for pin in self.pins:
            pin.setup("high" if self.active_low else "low")
        self.thread = threading.Thread(target=self._run, name="rgb-led", daemon=True)
        self.thread.start()

    def show(self, color, blink=None):
        rgb = self.COLORS[color] if isinstance(color, str) else tuple(color)
        with self.lock:
            self.color, self.blink = rgb, blink

    def off(self):
        self.show("off")
        self._write([0, 0, 0])

    def levels_at(self, now):
        """On/off level of each channel at time now (pure, for tests)."""
        with self.lock:
            color, blink = self.color, self.blink
        if blink:
            period = self.BLINK_PERIOD[blink]
            if (now % period) >= period / 2:
                return [0, 0, 0]
        phase = (now % self.PWM_PERIOD) / self.PWM_PERIOD
        return [1 if level >= 1 or (level > 0 and phase < level) else 0 for level in color]

    def _write(self, levels):
        for i, (pin, level) in enumerate(zip(self.pins, levels)):
            if self.levels[i] == level:
                continue
            try:
                pin.write(level ^ 1 if self.active_low else level)
                self.levels[i] = level
            except OSError as exc:
                log.warning("LED GPIO%s write failed: %s", pin.bcm, exc)

    def _run(self):
        while not stop_event.is_set():
            self._write(self.levels_at(self.clock()))
            with self.lock:
                dim = any(0 < level < 1 for level in self.color)
            time.sleep(self.PWM_PERIOD / 4 if dim else 0.02)
        self._write([0, 0, 0])


# Device states, highest priority first: Error > Recording > Low battery >
# Not connected > Ready; shutting down and booting come before.
SHUTDOWN = "shutting_down"
ERROR = "error"
RECORDING = "recording"
LOW_BATTERY = "low_battery"
NOT_CONNECTED = "not_connected"
READY = "ready"
BOOTING = "booting"
STATE_LED = {
    SHUTDOWN: ("white", "fast"),
    ERROR: ("red", "fast"),
    RECORDING: ("red", None),
    LOW_BATTERY: ("orange", "slow"),
    NOT_CONNECTED: ("yellow", None),
    READY: ("green", None),
    BOOTING: ("blue", "slow"),
}


def pick_state(booting, shutdown, errors, recording, battery_low, connected):
    """Single state shown on the LED for the given conditions."""
    if shutdown:
        return SHUTDOWN
    if errors:
        return ERROR
    if recording:
        return RECORDING
    if booting:
        return BOOTING
    if battery_low:
        return LOW_BATTERY
    if not connected:
        return NOT_CONNECTED
    return READY


def wifi_connected(ssid_now, wanted=None):
    """Connected to the hotspot (any network when no hotspot SSID is set)."""
    if wanted is None:
        wanted = HOTSPOT_SSID
    if not ssid_now:
        return False
    return not wanted or ssid_now == wanted


def record_unit_state():
    """(ActiveState, SubState) of video-record."""
    _, out = run(["systemctl", "show", RECORD_UNIT, "-p", "ActiveState", "-p", "SubState"],
                 timeout=10)
    values = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    return values.get("ActiveState", "unknown"), values.get("SubState", "")


def storage_error(directory=STORAGE_DIR, full_percent=STORAGE_FULL_PERCENT):
    """Text when recordings cannot be stored (read-only or full SD card), else None."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".write_test"
        probe.write_text("ok")
        probe.unlink()
    except OSError as exc:
        return f"storage not writable: {exc}"
    pct = disk_percent(directory)
    if pct >= full_percent:
        return f"storage {pct}% full"
    return None


def write_battery_file(percent, low, path=None, now=None):
    """Save the last battery reading for fleet-agent. Never raises. Nothing is
    written without a reader (BATTERY_CMD): fleet-agent then reports
    "configured": false."""
    if not BATTERY_CMD:
        return
    path = path or BATTERY_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "percent": None if percent is None else round(percent, 1),
            "low": bool(low),
            "configured": bool(BATTERY_CMD),
            "updated": round(time.time() if now is None else now, 1),
        }))
        tmp.replace(path)
    except OSError:
        pass


def write_power_source_file(source, on_backup_s, path=None, now=None):
    """Save main/backup for fleet-agent (/api/status "battery"). Never raises."""
    path = path or BATTERY_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "source": source,
            "on_backup_s": None if on_backup_s is None else round(on_backup_s),
            "percent": None,
            "low": False,
            "configured": True,
            "updated": round(time.time() if now is None else now, 1),
        }))
        tmp.replace(path)
    except OSError:
        pass


def set_backup_flag(on_backup, path=None):
    """Create/remove the flag that pauses uploads while on the backup battery."""
    path = path or BATTERY_BACKUP_FLAG
    try:
        if on_backup:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def clear_power_source_state(flag=None, path=None):
    """No battery signal: remove a backup flag or reading left by an earlier
    setting, otherwise uploads stay paused until a reboot. The file stays when
    BATTERY_CMD writes it."""
    set_backup_flag(False, path=flag)
    if not BATTERY_CMD:
        try:
            (path or BATTERY_FILE).unlink(missing_ok=True)
        except OSError:
            pass


class PowerSourceInput:
    """Reads the main/backup signal: "main", "backup" or None (cannot read)."""

    def __init__(self, pin, main_level=BATTERY_MAIN_LEVEL):
        self.pin = pin
        self.main_level = main_level

    def __call__(self):
        try:
            return "main" if self.pin.read() == self.main_level else "backup"
        except (OSError, ValueError):
            return None


def make_power_source(base):
    if BATTERY_GPIO is None:
        log.info("battery signal: off (set BATTERY_GPIO in .env)")
        clear_power_source_state()
        return None
    pin = SysfsGpio(BATTERY_GPIO, base)
    try:
        pin.setup("in")
    except OSError as exc:
        log.error("battery signal: GPIO%s not usable: %s", BATTERY_GPIO, exc)
        return None
    log.info("battery signal on GPIO%s (main = %s)", BATTERY_GPIO, "HIGH" if BATTERY_MAIN_LEVEL else "LOW")
    return PowerSourceInput(pin)


def read_battery_percent(cmd=BATTERY_CMD):
    """Battery charge in percent from BATTERY_CMD, None when unknown."""
    if not cmd:
        return None
    rc, out = run(["sh", "-c", cmd], timeout=10)
    try:
        return float(out.strip().split()[0]) if rc == 0 else None
    except (ValueError, IndexError):
        return None


class StatusMonitor:
    """Turns device conditions into the LED state and the haptic events.

    The probes are injectable for tests. tick() is called every STATUS_TICK.
    """

    def __init__(self, led, feedback, clock=time.monotonic, probes=None, events=None):
        self.led = led
        self.feedback = feedback
        self.clock = clock
        self.events = events or (lambda etype, event, **fields: None)
        p = probes or {}
        self.probe_uptime = p.get("uptime", uptime_seconds)
        self.probe_record = p.get("record", record_unit_state)
        self.probe_ssid = p.get("ssid", current_ssid)
        self.probe_errors = p.get("errors", self.collect_errors)
        self.probe_battery = p.get("battery", read_battery_percent)
        self.save_battery = p.get("battery_file", write_battery_file)
        self.probe_source = p.get("power_source")          # None = no battery signal
        self.save_source = p.get("power_source_file", write_power_source_file)
        self.set_backup_flag = p.get("backup_flag", set_backup_flag)
        self.started = clock()
        self.booting = True
        self.shutdown = False
        self.state = None
        self.recording = None
        self.connected = False
        self.net_failures = 0
        self.wifi_lost = False
        self.last_net_check = float("-inf")
        self.errors = set()
        self.battery_low = False
        self.last_battery_check = float("-inf")
        self.last_battery_alert = float("-inf")
        self.source = None            # confirmed "main" / "backup"
        self.source_seen = None       # last raw reading
        self.source_seen_since = None
        self.backup_since = None
        self.last_backup_alert = float("-inf")
        self.last_source_save = float("-inf")

    @staticmethod
    def collect_errors():
        errors = set()
        active, sub = record_unit_state()
        if active == "failed" or sub == "auto-restart":
            errors.add("camera: recorder restarting")
        for flag in ("camera", "mic"):
            if (ERROR_DIR / flag).exists():
                errors.add(f"{flag}: {(read_text(ERROR_DIR / flag) or '').strip()}")
        err = storage_error()
        if err:
            errors.add(err)
        return errors

    def shutting_down(self):
        self.shutdown = True
        self.show()

    def show(self):
        state = pick_state(self.booting, self.shutdown, self.errors, bool(self.recording),
                           self.battery_low, self.connected)
        if state != self.state:
            log.info("status: %s -> %s", self.state, state)
            self.state = state
        color, blink = STATE_LED[state]
        self.led.show(color, blink)
        return state

    def _button_did(self, action, now):
        t = LAST_BUTTON_ACTION.get(action)
        return t is not None and now - t < BUTTON_ECHO_WINDOW

    def tick(self):
        now = self.clock()
        if self.shutdown:
            return self.show()

        # Wi-Fi / hotspot
        if now - self.last_net_check >= NET_STATUS_INTERVAL:
            self.last_net_check = now
            ssid = self.probe_ssid()
            ok = wifi_connected(ssid)
            if ok:
                self.net_failures = 0
                self.connected = True
                if self.wifi_lost:
                    self.wifi_lost = False
                    log.info("status: hotspot connection restored")
                    self.events("device", "wifi_restored", ssid=ssid)
            else:
                self.net_failures += 1
                if self.connected and self.net_failures >= HOTSPOT_LOST_AFTER:
                    self.connected = False
                    if not self.booting:
                        log.warning("status: hotspot connection lost")
                        self.feedback.play(PATTERN_HOTSPOT_LOST)
                        self.wifi_lost = True
                        self.events("device", "wifi_lost")

        # end of boot: hotspot found or timeout
        if self.booting and (self.connected or now - self.started >= BOOT_TIMEOUT):
            self.booting = False
            log.info("status: boot finished (%s)",
                     "connected" if self.connected else "no hotspot")
            self.feedback.play(PATTERN_READY)

        # recording transitions (button, GUI or API)
        active, sub = self.probe_record()
        if active == "unknown":
            # systemctl did not answer (timeout under load right after boot):
            # keep the last state instead of reporting a false stop/start
            return self.show()
        recording = active in ("active", "reloading") or (active == "activating"
                                                          and sub != "auto-restart")
        if self.recording is not None and recording != self.recording:
            action = "start" if recording else "stop"
            by_button = self._button_did(action, now)
            if not by_button:
                self.feedback.play(PATTERN_START if recording else PATTERN_STOP)
            # "remote" = console or HTTP API (systemctl from outside)
            self.events("recording", action, source="button" if by_button else "remote")
        elif self.recording is None and recording and self.probe_uptime() < BOOT_TIMEOUT * 2:
            self.events("recording", "start", source="boot")
        self.recording = recording

        # errors (camera, mic, storage): vibrate when a new one appears
        errors = self.probe_errors()
        if errors - self.errors:
            log.warning("status: error %s", "; ".join(sorted(errors - self.errors)))
            self.feedback.play(PATTERN_ERROR)
            for err in sorted(errors - self.errors):
                self.events("device", "error", message=err)
        for err in sorted(self.errors - errors):
            self.events("device", "error_cleared", message=err)
        self.errors = errors

        # battery
        if now - self.last_battery_check >= BATTERY_CHECK_INTERVAL:
            self.last_battery_check = now
            pct = self.probe_battery()
            low = pct is not None and pct <= BATTERY_LOW_PERCENT
            if low and not self.battery_low:
                self.events("device", "battery_low", percent=pct)
            self.battery_low = low
            self.save_battery(pct, low)
        if self.battery_low and now - self.last_battery_alert >= BATTERY_REMIND_INTERVAL:
            self.last_battery_alert = now
            self.feedback.play(PATTERN_BATTERY_LOW)

        self.check_power_source(now)
        return self.show()

    def check_power_source(self, now):
        """Main or backup battery (spec 5.7, 5.8, 11.3 to 11.5, 11.8)."""
        if self.probe_source is None:
            return
        seen = self.probe_source()
        if seen is None:
            return
        if seen != self.source_seen:
            self.source_seen, self.source_seen_since = seen, now
        stable = now - self.source_seen_since >= BATTERY_STABLE_S
        if seen != self.source and (stable or self.source is None):
            first = self.source is None
            self.source = seen
            if seen == "backup":
                self.backup_since = now
                log.warning("battery: running on the BACKUP battery")
                self.events("device", "battery_backup")
                self.feedback.play(PATTERN_BATTERY_BACKUP)
                self.last_backup_alert = now
                self.set_backup_flag(True)
            else:
                on_backup = None if self.backup_since is None else now - self.backup_since
                self.backup_since = None
                self.set_backup_flag(False)
                if not first:
                    log.info("battery: back on the main battery (%.0f s on backup)", on_backup or 0)
                    self.events("device", "battery_main",
                                on_backup_s=None if on_backup is None else round(on_backup))
                    self.feedback.play(PATTERN_BATTERY_MAIN)
            self.last_source_save = float("-inf")
        elif self.source == "backup" and now - self.last_backup_alert >= BATTERY_BACKUP_REPEAT_S:
            self.last_backup_alert = now
            self.feedback.play(PATTERN_BATTERY_BACKUP)
        if self.source and now - self.last_source_save >= 5.0:
            self.last_source_save = now
            self.save_source(self.source, None if self.backup_since is None else now - self.backup_since)


def make_led(base):
    pins = (LED_R_GPIO, LED_G_GPIO, LED_B_GPIO)
    if any(p is None for p in pins):
        log.info("status LED: off (set LED_R_GPIO, LED_G_GPIO, LED_B_GPIO in .env)")
        return NullLed()
    led = RgbLed([SysfsGpio(p, base) for p in pins], active_low=LED_ACTIVE_LOW)
    led.setup()
    log.info("status LED: R GPIO%s, G GPIO%s, B GPIO%s%s", *pins,
             " (common anode)" if LED_ACTIVE_LOW else "")
    return led


def make_record_button(base, feedback):
    """Button 1: start/stop recording (holds as configured)."""
    button = SysfsGpio(BUTTON_GPIO, base)
    button.setup("in")
    set_pull(BUTTON_GPIO, "pu" if BUTTON_ACTIVE_LOW else "pd")
    holds = []
    if BUTTON_STOP_HOLD > 0:
        holds.append((BUTTON_STOP_HOLD, lambda: hold_recording(feedback)))
    if BUTTON_POWEROFF_HOLD > 0:
        holds.append((BUTTON_POWEROFF_HOLD, lambda: hold_poweroff(feedback)))
    if holds:
        ctl = ButtonController(
            button, lambda: press_recording(feedback), active_low=BUTTON_ACTIVE_LOW,
            holds=holds,
        )
        log.info("button 1 on GPIO%s: press = start, hold %.1f s = stop%s", BUTTON_GPIO,
                 BUTTON_STOP_HOLD,
                 f", hold {BUTTON_POWEROFF_HOLD:.1f} s = power off" if BUTTON_POWEROFF_HOLD else "")
    else:
        ctl = ButtonController(
            button, lambda: toggle_recording(feedback), active_low=BUTTON_ACTIVE_LOW
        )
        log.info("button 1 on GPIO%s: press = start/stop", BUTTON_GPIO)
    return ctl


def make_power_button(base, feedback):
    """Button 2: hold BUTTON2_HOLD = safe shutdown. Power on is done by the
    hardware when the button is on GPIO 3 (pulling it low wakes a halted Pi)."""
    if BUTTON2_GPIO is None:
        log.info("button 2 (power): off (set BUTTON2_GPIO in .env)")
        return None
    button = SysfsGpio(BUTTON2_GPIO, base)
    button.setup("in")
    if BUTTON2_GPIO not in (2, 3):  # GPIO 2/3 have fixed pull-ups
        set_pull(BUTTON2_GPIO, "pu" if BUTTON2_ACTIVE_LOW else "pd")
    log.info("button 2 on GPIO%s: hold %.1f s = shut down%s", BUTTON2_GPIO, BUTTON2_HOLD,
             "" if BUTTON2_GPIO == 3 else " (power on needs GPIO 3 or a power circuit)")
    return ButtonController(
        button, lambda: log.info("button 2: short press ignored, hold %.1f s to shut down",
                                 BUTTON2_HOLD),
        active_low=BUTTON2_ACTIVE_LOW, holds=[(BUTTON2_HOLD, lambda: hold_poweroff(feedback))],
    )


def control_loop():
    """Buttons, status LED and haptic events. Runs until the agent stops."""
    global STATUS
    base = gpio_base()
    feedback = make_feedback(base)
    led = make_led(base)
    controllers = []
    if BUTTON_ENABLED:
        controllers.append(make_record_button(base, feedback))
    power = make_power_button(base, feedback)
    if power is not None:
        controllers.append(power)
    log.info("feedback on GPIO%s", FEEDBACK_GPIO)
    source = make_power_source(base)
    STATUS = StatusMonitor(led, feedback, probes={"power_source": source} if source else None)
    STATUS.show()
    next_status = 0.0
    try:
        while not stop_event.wait(BUTTON_POLL):
            for ctl in controllers:
                ctl.poll()
            now = time.monotonic()
            if now >= next_status:
                next_status = now + STATUS_TICK
                try:
                    STATUS.tick()
                except Exception:
                    log.exception("status tick failed")
    finally:
        feedback.off()
        led.off()


# --- Task runner ------------------------------------------------------------


def run_task(name, fn, interval=None, start_delay=0):
    """Run fn once (interval=None) or every interval seconds. Exceptions are logged, never fatal."""
    if start_delay and stop_event.wait(start_delay):
        return
    while True:
        try:
            fn()
        except Exception:
            log.exception("task %s failed", name)
        if interval is None or stop_event.wait(interval):
            return


def build_tasks():
    net = NetworkPolicy()
    cpu_logger = {}

    def cpu_tick():
        if "logger" not in cpu_logger:
            cpu_logger["logger"] = make_cpu_logger()
        msg = build_cpu_message()
        print(msg, flush=True)
        cpu_logger["logger"].info(msg)

    return [
        ("led", disable_leds, None, 0),
        ("network", net.tick, NET_TICK, NET_START_DELAY),
        ("wireguard", wireguard_check, WG_CHECK_INTERVAL, 0),
        ("cpu_log", cpu_tick, CPU_LOG_INTERVAL, 0),
        ("disk", disk_cleanup, DISK_CHECK_INTERVAL, 0),
        # loops on its own; the interval only retries after a GPIO setup failure
        ("control", control_loop, 30, 0),
    ]


HAPTIC_USAGE = """usage: health_agent.py haptic <command>
  effects                                   list the effects
  play <effect> [freq_hz]                   e.g. play click
  vibrate <pct> <ms> [freq_hz]              e.g. vibrate 70 1000
  sweep <start> <stop> <step> <dwell_ms> [pct]   e.g. sweep 120 260 5 400
  serve                                     read live commands from stdin (slider GUI):
      vib <pct> <hz> <on_ms> <off_ms>       off_ms 0 = continuous; runs until the next command
      play <effect> <hz> | stop             (stops by itself after 10 min, and on EOF)
Runs on its own, next to health-agent; set the result as LRA_FREQ_HZ in .env."""


SERVE_MAX_MS = 600000  # a forgotten slider session stops after 10 min


def haptic_serve(stream, out=print):
    """Live control for the slider GUI: one command per line on stream."""
    fb = LraFeedback(SysfsPwm(PWM_CHIP, PWM_CHANNEL))
    fb.setup()
    out("ready", flush=True)
    try:
        for line in stream:
            parts = line.split()
            if not parts:
                continue
            try:
                cmd = parts[0]
                if cmd == "stop":
                    fb.off()
                    out("ok stop", flush=True)
                    continue
                hz = int(parts[2]) if len(parts) > 2 else LRA_FREQ_HZ
                if not LRA_FREQ_MIN_HZ <= hz <= LRA_FREQ_MAX_HZ:
                    raise ValueError(f"frequency {hz} outside {LRA_FREQ_MIN_HZ}..{LRA_FREQ_MAX_HZ}")
                if cmd == "play":
                    fb.frequency_hz = hz
                    fb.play(parts[1])
                elif cmd == "vib":
                    amp = min(max(int(parts[1]), 0), 100) * 10
                    on_ms = max(int(parts[3]), 5) if len(parts) > 3 else 0
                    off_ms = max(int(parts[4]), 0) if len(parts) > 4 else 0
                    fb.frequency_hz = hz
                    if amp == 0:
                        fb.off()
                    elif off_ms == 0:
                        fb.play([(amp, 0, SERVE_MAX_MS)])
                    else:
                        n = SERVE_MAX_MS // (on_ms + off_ms)
                        fb.play([(amp, 0, on_ms), (0, 0, off_ms)] * n)
                else:
                    raise ValueError(f"unknown command {cmd!r}")
                out("ok " + " ".join(parts), flush=True)
            except (ValueError, IndexError) as exc:
                out(f"error {exc}", flush=True)
            except OSError as exc:
                out(f"error PWM: {exc}", flush=True)
    finally:
        fb.off()
        try:
            fb.pwm.enable(True)  # leave it as health-agent expects
        except OSError:
            pass
    return 0


def haptic_cli(args):
    """Bench test for the LRA, like the ESP32 firmware's serial console."""
    if not args or args[0] in ("-h", "--help", "help"):
        print(HAPTIC_USAGE)
        return 0
    cmd, rest = args[0], args[1:]
    if cmd == "serve":
        try:
            return haptic_serve(sys.stdin)
        except KeyboardInterrupt:
            return 0
    if cmd == "effects":
        for name, steps in LRA_EFFECTS.items():
            print(f"{name:13s} {sum(ms for _, _, ms in steps):5d} ms")
        return 0
    try:
        nums = [int(x) for x in (rest[1:] if cmd == "play" else rest)]
    except ValueError:
        print(HAPTIC_USAGE)
        return 2
    freq = LRA_FREQ_HZ
    if cmd == "play" and rest:
        steps = LRA_EFFECTS.get(rest[0])
        if steps is None:
            print(f"unknown effect {rest[0]!r}; try: haptic effects")
            return 2
        freq = nums[0] if nums else freq
    elif cmd == "vibrate" and len(nums) in (2, 3):
        pct, ms = nums[0], nums[1]
        freq = nums[2] if len(nums) == 3 else freq
        steps = [(min(max(pct, 1), 100) * 10, 0, ms)]
    elif cmd == "sweep" and len(nums) in (4, 5):
        start, stop, step, dwell = nums[:4]
        amp = min(max(nums[4] if len(nums) == 5 else 60, 1), 100) * 10
        if step <= 0:
            print("step must be > 0")
            return 2
        sign = 1 if stop >= start else -1
        freqs = list(range(start, stop + sign, sign * step))
        steps = None
    else:
        print(HAPTIC_USAGE)
        return 2
    if not LRA_FREQ_MIN_HZ <= freq <= LRA_FREQ_MAX_HZ:
        print(f"frequency must be {LRA_FREQ_MIN_HZ}..{LRA_FREQ_MAX_HZ} Hz")
        return 2
    pwm = SysfsPwm(PWM_CHIP, PWM_CHANNEL)
    fb = LraFeedback(pwm, frequency_hz=freq)
    try:
        fb.setup()
        if steps is not None:
            fb.play(steps, wait=True)
        else:
            for hz in freqs:
                if not LRA_FREQ_MIN_HZ <= hz <= LRA_FREQ_MAX_HZ:
                    continue
                print(f"sweep {hz} Hz", flush=True)
                fb.frequency_hz = hz
                fb.play([(amp, 0, dwell)], wait=True)
    except OSError as exc:
        print(f"error: {exc}")
        return 1
    except KeyboardInterrupt:
        pass
    finally:
        fb.off()
    return 0


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "haptic":
        logging.basicConfig(level=logging.WARNING)
        sys.exit(haptic_cli(sys.argv[2:]))
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop_event.set())

    threads = [
        threading.Thread(target=run_task, args=task, name=task[0], daemon=True)
        for task in build_tasks()
    ]
    for t in threads:
        t.start()
    log.info("health-agent started")
    stop_event.wait()
    log.info("health-agent stopping")


if __name__ == "__main__":
    main()
