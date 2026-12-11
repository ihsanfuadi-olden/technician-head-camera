#!/bin/bash
# Records the camera into fixed-length MP4 segments in /dev/shm and copies the
# same H.264 stream to the local RTSP server (live view). Segments are checked
# with ffprobe before upload.sh may take them.

if [ -z "${DEVICE_UUID:-}" ]; then
    echo "ERROR: DEVICE_UUID not set (expected in /etc/technical-head/.env)" >&2
    exit 1
fi

# ==== Configuration ====
OUTDIR="/dev/shm"
VIDEO_DEVICE="/dev/video0"
FRAMERATE="${FRAMERATE:-10}"
case "$FRAMERATE" in ''|*[!0-9]*) FRAMERATE=10 ;; esac
VIDEO_SIZE="1920x1080"
# Segment length in seconds; the server joins the segments into longer files.
SEGMENT_TIME="${SEGMENT_TIME:-10}"

# ---- Options from /etc/technical-head/.env ----
# Audio from an I2S/USB microphone, muxed into the same MP4 and RTSP stream.
#   AUDIO_ENABLE   auto = use the mic when an ALSA capture card exists,
#                  1 = required (missing mic = error flag), 0 = video only
#   AUDIO_DEVICE   auto = first capture card from arecord -l (as plughw, ALSA converts
#                  the I2S 32-bit samples), or e.g. plughw:CARD=sndrpigooglevoi
#   AUDIO_CHANNELS 2 for I2S MEMS mics (data on one slot), 1 for most USB mics
#   AUDIO_SLOT     left|right: which slot carries the mic (SEL pin low = left)
#   AUDIO_GAIN_DB  digital gain; I2S MEMS mics are quiet (default 20)
#   AUDIO_OFFSET_MS shift audio against video after a clap test (+ = later)
AUDIO_ENABLE="${AUDIO_ENABLE:-0}"
AUDIO_DEVICE="${AUDIO_DEVICE:-auto}"
AUDIO_CHANNELS="${AUDIO_CHANNELS:-2}"
AUDIO_SLOT="${AUDIO_SLOT:-left}"
AUDIO_RATE="${AUDIO_RATE:-48000}"
AUDIO_GAIN_DB="${AUDIO_GAIN_DB:-20}"
AUDIO_BITRATE="${AUDIO_BITRATE:-64k}"
AUDIO_OFFSET_MS="${AUDIO_OFFSET_MS:-0}"
# Rotation stored as metadata in the MP4 (players rotate on playback, no
# re-encode on the Pi): 0, 90, 180 or 270. The RTSP live view carries no rotation.
VIDEO_ROTATE="${VIDEO_ROTATE:-0}"
# Fragmented MP4: a segment cut off by a crash or power loss stays playable up
# to the last fragment instead of losing the whole file (no moov at the end).
MP4_FRAGMENTED="${MP4_FRAGMENTED:-1}"
# Error flags read by health-agent (vibration feedback, console)
ERROR_DIR="/dev/shm/thc"
VIDEO_BITRATE=1500000
# Capture goes through v4l2-ctl with 3 mmap buffers, piped into ffmpeg.
# ffmpeg's own v4l2 input requests many 1080p H.264 buffers, which fails at
# STREAMON ("Operation not permitted") with gpu_mem=128.
V4L2_BUFFERS=3
VIDEO_WIDTH="${VIDEO_SIZE%x*}"
VIDEO_HEIGHT="${VIDEO_SIZE#*x}"
CONFIG_DIR="$HOME"
# Frame rate saved from the camera settings (fleet-agent /api/camera/framerate)
# wins over FRAMERATE in .env.
FPS_OVERRIDE=""
{ read -r FPS_OVERRIDE < "$CONFIG_DIR/framerate.txt"; } 2>/dev/null || true
case "$FPS_OVERRIDE" in
    ''|*[!0-9]*) ;;
    *) [ "$FPS_OVERRIDE" -ge 5 ] && [ "$FPS_OVERRIDE" -le 30 ] && FRAMERATE="$FPS_OVERRIDE" ;;
esac
# ffmpeg writes here; validated segments are moved to OUTDIR for the uploader.
# Must be on the same filesystem as OUTDIR so the mv is atomic.
STAGEDIR="/dev/shm/staging"
MIN_SEGMENT_DURATION=5
VALIDATE_INTERVAL=2
# Touched on every segment moved to OUTDIR; the watchdog checks it is fresh
READY_MARKER="/dev/shm/last_segment_ready"
# Live view: the same H.264 stream is copied (no transcode) to the local
# mediamtx RTSP server, viewable at rtsp://<host>:8554/cam
RTSP_URL="rtsp://127.0.0.1:8554/cam"
# Camera stack, from /etc/technical-head/.env: "legacy" (bcm2835-v4l2 H.264 on
# /dev/video0, the default) or "libcamera" (libcamera-vid, see
# libcamera_capture.sh). Both record to the same requirements; they differ only
# in how auto exposure works.
CAMERA_STACK="${CAMERA_STACK:-legacy}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# A failure on either side of the capture pipe fails the pipeline
set -o pipefail

# Saved by the API as exposure_mode.txt, in v4l2 auto_exposure values:
# 0 = auto exposure (default), 1 = manual (with gain lock).
read_exposure_mode() {
    local mode=""
    { read -r mode < "$CONFIG_DIR/exposure_mode.txt"; } 2>/dev/null || true
    case "$mode" in
        1) echo 1 ;;
        *) echo 0 ;;
    esac
}

# H.264 capture from the camera to stdout. v4l2-ctl prints a progress line to
# stderr every second; drop those so real errors stay visible in the journal.
capture_h264() {
    if [ "$CAMERA_STACK" = "libcamera" ]; then
        # The caller's arguments are v4l2-ctl options (--stream-to=-)
        libcamera_capture -o -
        return
    fi
    v4l2-ctl -d "$VIDEO_DEVICE" \
        --set-fmt-video=width="$VIDEO_WIDTH",height="$VIDEO_HEIGHT",pixelformat=H264 \
        --stream-mmap="$V4L2_BUFFERS" "$@" \
        2> >(grep --line-buffered -v ' fps$' >&2)
}

# ==== Ensure output directories exist ====
mkdir -p "$OUTDIR" "$STAGEDIR" "$ERROR_DIR"

# --- Microphone ---
# First ALSA capture card as hw:CARD=<id>, empty when there is none
first_capture_card() {
    arecord -l 2>/dev/null | sed -n 's/^card [0-9]*: \([^ ]*\) .*/\1/p' | head -n1
}

# Sets AUDIO_IN (ALSA device) and AUDIO_FMT, or leaves them empty for video only
AUDIO_IN=""
AUDIO_FMT=""
resolve_audio() {
    rm -f "$ERROR_DIR/mic"
    case "$AUDIO_ENABLE" in 0|off|no) echo "Audio: disabled"; return ;; esac
    local dev="$AUDIO_DEVICE" card
    if [ "$dev" = "auto" ]; then
        card=$(first_capture_card)
        [ -n "$card" ] && dev="plughw:CARD=$card"
    fi
    if [ "$dev" = "auto" ] || [ -z "$dev" ]; then
        if [ "$AUDIO_ENABLE" = 1 ]; then
            echo "ERROR: AUDIO_ENABLE=1 but no microphone (no ALSA capture card); recording video only"
            echo "no capture card" > "$ERROR_DIR/mic"
        else
            echo "Audio: no microphone found, recording video only"
        fi
        return
    fi
    # 0.3 s test read: catches a wrong card name or a missing overlay before ffmpeg starts
    local fmt
    for fmt in S32_LE S16_LE; do
        if timeout 5 arecord -q -D "$dev" -c "$AUDIO_CHANNELS" -r "$AUDIO_RATE" -f "$fmt" -d 1 \
                -t raw /dev/null 2>/dev/null; then
            AUDIO_FMT="$fmt"
            break
        fi
    done
    if [ -z "$AUDIO_FMT" ]; then
        echo "ERROR: microphone $dev cannot be opened; recording video only"
        echo "cannot open $dev" > "$ERROR_DIR/mic"
        return
    fi
    AUDIO_IN="$dev"
    echo "Audio: $AUDIO_IN ($AUDIO_FMT via arecord), ${AUDIO_CHANNELS} ch (${AUDIO_SLOT} slot), ${AUDIO_RATE} Hz, +${AUDIO_GAIN_DB} dB, AAC ${AUDIO_BITRATE}"
}

# ffmpeg -af chain: pick the mic slot, cut DC/rumble, gain
audio_filter() {
    local pick="c0"
    [ "$AUDIO_CHANNELS" -ge 2 ] && [ "$AUDIO_SLOT" = "right" ] && pick="c1"
    echo "pan=mono|c0=${pick},highpass=f=80,volume=${AUDIO_GAIN_DB}dB"
}

segment_movflags() {
    if [ "$MP4_FRAGMENTED" = 1 ]; then
        echo "+frag_keyframe+empty_moov+default_base_moof"
    else
        echo "+faststart"
    fi
}

# --- File names after a boot without a synced clock ---
# The Pi has no RTC: after a power cut the clock restarts at the last time systemd
# saved (up to ~30 min old) until NTP syncs, so the first files get old names, and
# one name can repeat a file from before the power cut. Two guards:
#  1. Started without a synced clock: hold the segments in STAGEDIR until NTP syncs
#     (at most CLOCK_WAIT_S), then move the pre-sync names forward by the clock jump,
#     so they get their real time.
#  2. Always: a name never goes back to or before the last name moved, also across
#     reboots (CLOCK_STATE on the SD card). If NTP never comes, names continue from
#     the last one (+1 s), unique and in order.
NTP_SYNC_FILE="${THC_NTP_SYNC_FILE:-/run/systemd/timesync/synchronized}"
CLOCK_WAIT_S="${CLOCK_WAIT_S:-90}"
CLOCK_STATE="${THC_CLOCK_STATE:-/var/lib/technical-head/clock/last_segment_time}"
uptime_s() { cut -d' ' -f1 /proc/uptime; }
clock_base() { awk -v now="$(date +%s.%N)" '{printf "%.3f", now - $1}' /proc/uptime; }   # wall - uptime
CLOCK_FIX=0 CLOCK_BASE0="" CLOCK_START_UP="" CLOCK_JUMP="" CLOCK_SYNC_OLD=""
if [ ! -e "$NTP_SYNC_FILE" ]; then
    CLOCK_FIX=1
    CLOCK_BASE0=$(clock_base)
    CLOCK_START_UP=$(uptime_s)
fi

# 0 = go on moving segments, 1 = hold them (still waiting for NTP)
clock_hold() {
    [ "$CLOCK_FIX" = 1 ] || return 1
    if [ -e "$NTP_SYNC_FILE" ]; then
        local up base1
        up=$(uptime_s); base1=$(clock_base)
        # rounded, not truncated: a 59.8 s jump is 60 s
        CLOCK_JUMP=$(awk -v a="$base1" -v b="$CLOCK_BASE0" 'BEGIN {j = a - b; printf "%d", j < 0 ? j - 0.5 : j + 0.5}')
        CLOCK_SYNC_OLD=$(awk -v u="$up" -v b="$CLOCK_BASE0" 'BEGIN {printf "%d", u + b}')
        CLOCK_FIX=2
        echo "[$(date)] Clock synced, it moved ${CLOCK_JUMP} s: names before the sync get the real time"
        return 1
    fi
    if awk -v u="$(uptime_s)" -v s="$CLOCK_START_UP" -v w="$CLOCK_WAIT_S" 'BEGIN {exit !(u - s < w)}'; then
        touch "$READY_MARKER"   # holding on purpose, not stuck
        return 0
    fi
    CLOCK_FIX=3
    echo "[$(date)] No clock sync after ${CLOCK_WAIT_S} s: names continue from the last file"
    return 1
}

name_epoch() {   # <file> -> epoch from ..._video_YYYYmmdd-HHMMSS.mp4
    local t
    t=$(basename "$1" .mp4); t=${t##*_}
    date -d "${t:0:4}-${t:4:2}-${t:6:2} ${t:9:2}:${t:11:2}:${t:13:2}" +%s 2>/dev/null
}

# Prints the name the segment should get (the same name when it is fine).
# fixed_name <file> [<next file> <duration s>]
# ffmpeg names a file when it opens it, but the first file after a start also holds the
# frames that waited in the pipe while ffmpeg was starting, so its name is a few seconds
# late. A file cannot run into the next
# one, so when name + duration passes the next name, it starts at next - duration.
fixed_name() {
    local f="$1" t last n d
    t=$(name_epoch "$f") || { basename "$f"; return; }
    [ -n "$t" ] || { basename "$f"; return; }
    if [ -n "${2:-}" ] && n=$(name_epoch "$2") && [ -n "$n" ]; then
        d=$(awk -v x="${3:-0}" 'BEGIN {printf "%d", x + 0.5}')
        [ $((t + d)) -gt $((n + 1)) ] && t=$((n - d))
    fi
    if [ "$CLOCK_FIX" = 2 ] && [ "${CLOCK_JUMP:-0}" -ge 2 ] && [ "$t" -le $((CLOCK_SYNC_OLD + VALIDATE_INTERVAL + 2)) ]; then
        t=$((t + CLOCK_JUMP))
    fi
    { read -r last < "$CLOCK_STATE"; } 2>/dev/null || last=""
    case "$last" in ''|*[!0-9]*) last=0 ;; esac
    [ "$t" -le "$last" ] && t=$((last + 1))
    echo "${DEVICE_UUID}_video_$(date -d "@$t" +%Y%m%d-%H%M%S).mp4"
}

remember_name() {   # <name>: the newest name moved, kept across reboots
    local t
    t=$(name_epoch "$1") || return 0
    [ -n "$t" ] || return 0
    { echo "$t" > "$CLOCK_STATE.tmp" && mv -f "$CLOCK_STATE.tmp" "$CLOCK_STATE"; } 2>/dev/null || true
}

# --- Segment validation ---
# Probe each finished segment in STAGEDIR. Valid ones are moved to OUTDIR,
# corrupt or short ones are deleted. Segments left over after a stop or crash
# are handled by the loop once ffmpeg is running again.
validate_pass() {
    local files=() f duration size name
    clock_hold && return 0
    for f in "$STAGEDIR"/"${DEVICE_UUID}"_video_*.mp4; do
        [ -e "$f" ] && files+=("$f")
    done
    # Names sort chronologically, so a newer sibling proves the older segment
    # is closed. The last one is ffmpeg's active segment: skip it without
    # forking lsof.
    local all=("${files[@]}") i=-1 next
    if [ ${#files[@]} -gt 0 ]; then
        unset 'files[${#files[@]}-1]'
    fi

    for f in "${files[@]}"; do
        i=$((i + 1)); next="${all[i + 1]:-}"   # the file after it (proves where it ends)
        # Still open (e.g. rollover lag), check it on a later pass
        lsof "$f" >/dev/null 2>&1 && continue

        # Header-only files (e.g. the 48-byte first segment)
        size=$(stat -c %s "$f" 2>/dev/null || echo 0)
        if [ "$size" -lt 5120 ]; then
            echo "[$(date)] Discarding tiny segment: $(basename "$f") (${size} bytes)"
            rm -f "$f"
            continue
        fi

        # one ffprobe pass: duration and video frame count (frames go into the event)
        probe=$(nice -n 10 ffprobe -v error -count_packets -select_streams v:0 \
            -show_entries format=duration:stream=nb_read_packets \
            -of default=noprint_wrappers=1 "$f" 2>/dev/null)
        duration=$(echo "$probe" | sed -n 's/^duration=//p' | head -n1)
        frames=$(echo "$probe" | sed -n 's/^nb_read_packets=//p' | head -n1)
        if [ -z "$duration" ]; then
            echo "[$(date)] Discarding corrupt/unreadable segment: $(basename "$f") (${size} bytes)"
            rm -f "$f"
        elif awk -v d="$duration" -v min="$MIN_SEGMENT_DURATION" 'BEGIN {exit !(d < min)}'; then
            echo "[$(date)] Discarding short segment: $(basename "$f") (duration: ${duration}s, ${size} bytes)"
            rm -f "$f"
        else
            name=$(fixed_name "$f" "$next" "$duration")
            [ "$name" != "$(basename "$f")" ] && echo "[$(date)] Renamed $(basename "$f") -> $name (clock was not synced)"
            if mv "$f" "$OUTDIR/$name"; then
                touch "$READY_MARKER"
                remember_name "$name"
                echo "[$(date)] Moved segment: $name (duration: ${duration}s, ${frames:-?} frames, ${size} bytes)"
                emit_segment_event "$name" "$duration" "${frames:-0}" "$size"
            fi
        fi
    done
}

# --- Events: one JSON line per segment, sent to the server by upload.sh ---
EVENTS_DIR="${THC_EVENTS_DIR:-/var/lib/technical-head/events}"
EVENTS_MAX_BYTES="${THC_EVENTS_MAX_BYTES:-20971520}"
emit_segment_event() {   # <file> <duration_s> <frames> <bytes>
    local spool="$EVENTS_DIR/recorder.jsonl" now id
    mkdir -p "$EVENTS_DIR" 2>/dev/null || return 0
    [ "$(stat -c %s "$spool" 2>/dev/null || echo 0)" -gt "$EVENTS_MAX_BYTES" ] && return 0
    local synced=false boot up
    now=$(date +%s.%3N)
    id=$(cat /proc/sys/kernel/random/uuid 2>/dev/null || echo "$now-$$")
    [ -e "${THC_NTP_SYNC_FILE:-/run/systemd/timesync/synchronized}" ] && synced=true
    boot=$(tr -d '-' < /proc/sys/kernel/random/boot_id 2>/dev/null | cut -c1-8)
    up=$(cut -d' ' -f1 /proc/uptime 2>/dev/null)
    printf '{"id":"%s","ts":"%s","epoch":%s,"device":"%s","type":"segment","event":"closed","clock_synced":%s,"boot_id":"%s","uptime_s":%s,"file":"%s","duration_s":%s,"frames":%s,"expected_frames":%s,"bytes":%s,"fps":%s}\n' \
        "$id" "$(date +%Y-%m-%dT%H:%M:%S.%3N%:z)" "$now" "$DEVICE_UUID" "$synced" "${boot:-unknown}" "${up:-null}" \
        "$1" "$2" "$3" "$((SEGMENT_TIME * FRAMERATE))" "$4" "$FRAMERATE" >> "$spool" 2>/dev/null || true
}

validate_loop() {
    while true; do
        validate_pass
        sleep "$VALIDATE_INTERVAL"
    done
}

# --- Graceful Shutdown Logic ---
FFMPEG_PID=""
WATCHDOG_PID=""
VALIDATOR_PID=""
ARECORD_PID=""

# SIGINT, then SIGTERM after STOP_INT_S, then SIGKILL after STOP_TERM_S more.
# ffmpeg finalises the MP4 on SIGINT and on SIGTERM.
STOP_INT_S="${STOP_INT_S:-5}"
STOP_TERM_S="${STOP_TERM_S:-5}"
wait_gone() {   # pid seconds -> 0 when the process is gone
    local i
    for ((i = 0; i < $2 * 5; i++)); do
        kill -0 "$1" 2>/dev/null || return 0
        sleep 0.2
    done
    ! kill -0 "$1" 2>/dev/null
}
stop_ffmpeg() {
    kill -SIGINT "$1" 2>/dev/null
    if ! wait_gone "$1" "$STOP_INT_S"; then
        echo "[$(date)] FFmpeg ignored SIGINT, sending SIGTERM"
        kill -SIGTERM "$1" 2>/dev/null
        if ! wait_gone "$1" "$STOP_TERM_S"; then
            echo "[$(date)] FFmpeg still running, sending SIGKILL"
            kill -SIGKILL "$1" 2>/dev/null
        fi
    fi
    wait "$1" 2>/dev/null
}

cleanup() {
    echo "[$(date)] Caught termination signal! Stopping FFmpeg..."
    # SIGINT lets ffmpeg write the MP4 trailer. A stop that lands while ffmpeg is
    # still starting can be lost (a background job starts with SIGINT ignored until
    # ffmpeg installs its handler), so stop_ffmpeg escalates instead of hanging.
    [ -n "$FFMPEG_PID" ] && stop_ffmpeg "$FFMPEG_PID"

    # Kill the watchdog and validator background loops
    [ -n "$WATCHDOG_PID" ] && kill "$WATCHDOG_PID" 2>/dev/null
    [ -n "$VALIDATOR_PID" ] && kill "$VALIDATOR_PID" 2>/dev/null
    [ -n "$ARECORD_PID" ] && kill "$ARECORD_PID" 2>/dev/null

    echo "[$(date)] Recorder stopped cleanly."
    exit 0
}
trap cleanup SIGTERM SIGINT

echo "Camera stack: $CAMERA_STACK"
case "$CAMERA_STACK" in
    legacy|libcamera) ;;
    *) echo "ERROR: CAMERA_STACK must be legacy or libcamera, got '$CAMERA_STACK'" >&2; exit 1 ;;
esac

if [ "$CAMERA_STACK" = "libcamera" ]; then
    # shellcheck source=libcamera_capture.sh
    source "$SCRIPT_DIR/libcamera_capture.sh"
    libcamera_build_args
else
# ==== Legacy (bcm2835-v4l2) camera setup ====
v4l2-ctl -d /dev/video0 -p $FRAMERATE
v4l2-ctl -d /dev/video0 -c repeat_sequence_header=1
v4l2-ctl -d /dev/video0 -c video_bitrate=$VIDEO_BITRATE
# Exposure mode (auto or manual) is set by apply_camera_config below

# name:v4l2_control:fallback (values persisted in $CONFIG_DIR/<name>.txt)
# An empty fallback means "leave at the camera default until a value is saved".
# Keep names in sync with CAMERA_SETTINGS in fleet_agent.py. Order matters:
# white_balance_preset comes before the manual balances (which switch it off),
# and iso_auto before iso.
CAMERA_SETTINGS=(
    "brightness:brightness:60"
    "contrast:contrast:50"
    "exposure:exposure_time_absolute:550"
    "sharpness:sharpness:80"
    "saturation:saturation:"
    "exposure_bias:auto_exposure_bias:"
    "exposure_dynamic_framerate:exposure_dynamic_framerate:"
    "iso_auto:iso_sensitivity_auto:"
    "iso:iso_sensitivity:"
    "white_balance_preset:white_balance_auto_preset:"
    "red_balance:red_balance:"
    "blue_balance:blue_balance:"
    "metering_mode:exposure_metering_mode:"
    "scene_mode:scene_mode:"
    "image_stabilization:image_stabilization:"
    "color_effects:color_effects:"
    "color_effects_cbcr:color_effects_cbcr:"
    "horizontal_flip:horizontal_flip:"
    "vertical_flip:vertical_flip:"
    "power_line_frequency:power_line_frequency:"
    "bitrate:video_bitrate:$VIDEO_BITRATE"
    "i_frame_period:h264_i_frame_period:"
    "min_qp:h264_minimum_qp_value:"
    "max_qp:h264_maximum_qp_value:"
)

# Controls that must be switched to manual before the value sticks
camera_prereq() {
    case "$1" in
        iso_sensitivity) echo "iso_sensitivity_auto=0" ;;
        red_balance|blue_balance) echo "white_balance_auto_preset=0" ;;
    esac
}

apply_camera_config() {
    echo "--- Reading Camera Configurations ---"
    local ae_mode
    ae_mode=$(read_exposure_mode)
    # Manual mode must be active before exposure_time_absolute sticks. In auto
    # mode the camera picks exposure and gain, so the saved exposure is skipped.
    v4l2-ctl -d "$VIDEO_DEVICE" -c auto_exposure="$ae_mode"
    if [ "$ae_mode" = 0 ]; then echo "Exposure mode: auto"; else echo "Exposure mode: manual"; fi
    local entry name hw fallback value prereq
    for entry in "${CAMERA_SETTINGS[@]}"; do
        IFS=: read -r name hw fallback <<< "$entry"
        [ "$ae_mode" = 0 ] && [ "$hw" = "exposure_time_absolute" ] && continue
        value=""
        read -r value < "$CONFIG_DIR/${name}.txt" 2>/dev/null || true
        value="${value:-$fallback}"
        [ -z "$value" ] && continue
        prereq=$(camera_prereq "$hw")
        [ -n "$prereq" ] && v4l2-ctl -d "$VIDEO_DEVICE" -c "$prereq"
        echo "Applying: $name ($hw) = $value"
        v4l2-ctl -d "$VIDEO_DEVICE" -c "${hw}=${value}" || echo "WARN: failed to set $hw=$value"
    done
}

apply_camera_config

echo "--- Configurations Applied ---"

v4l2-ctl --log-status
fi
# ==== End of camera setup ====

echo "Starting FFmpeg recording ..."

# Warm up the camera before starting recording. A cold H.264 encoder delivers
# no frames until it has seeded SPS/PPS + a keyframe, which yields a
# header-only ~48-byte first segment. Each attempt stream-copies ~1s to a
# tmpfs probe file and passes only if the probe holds real data. If the
# encoder never comes up, exit and let systemd restart with a fresh open.
WARMUP_PROBE="/dev/shm/warmup_probe.h264"
WARMUP_ATTEMPTS=1
WARMUP_MIN_BYTES=4096
WARMUP_OK=0

for ((attempt = 1; attempt <= WARMUP_ATTEMPTS; attempt++)); do
    echo "Running warm-up capture (attempt ${attempt}/${WARMUP_ATTEMPTS})..."
    rm -f "$WARMUP_PROBE"
    # ~2s of frames at FRAMERATE
    if [ "$CAMERA_STACK" = "libcamera" ]; then
        # libcamera also needs a few seconds to open the camera
        timeout 20 env LIBCAMERA_LOG_LEVELS="*:WARN" libcamera-vid "${LIBCAMERA_ARGS[@]}" \
          --frames $((FRAMERATE * 2)) -o "$WARMUP_PROBE" >/dev/null 2>&1
    else
        timeout 10 v4l2-ctl -d "$VIDEO_DEVICE" \
          --set-fmt-video=width="$VIDEO_WIDTH",height="$VIDEO_HEIGHT",pixelformat=H264 \
          --stream-mmap="$V4L2_BUFFERS" --stream-count=$((FRAMERATE * 2)) \
          --stream-to="$WARMUP_PROBE" >/dev/null 2>&1
    fi

    probe_size=$(stat -c %s "$WARMUP_PROBE" 2>/dev/null || echo 0)
    rm -f "$WARMUP_PROBE"

    if [ "$probe_size" -ge "$WARMUP_MIN_BYTES" ]; then
        echo "Warm-up complete (probe ${probe_size} bytes)."
        WARMUP_OK=1
        break
    fi

    echo "Warm-up attempt ${attempt} produced ${probe_size} bytes (<${WARMUP_MIN_BYTES}); encoder not ready."
done

if [ "$WARMUP_OK" -ne 1 ]; then
    echo "ERROR: Warm-up produced no frames after ${WARMUP_ATTEMPTS} attempts. Exiting for restart."
    echo "warm-up produced no frames" > "$ERROR_DIR/camera"
    exit 1
fi
rm -f "$ERROR_DIR/camera"

# ==== Run capture | ffmpeg ====
# $! is ffmpeg's PID. On shutdown cleanup() signals ffmpeg; v4l2-ctl then gets
# SIGPIPE on its next frame and exits.
resolve_audio

TEE_OUT="[f=segment:segment_time=${SEGMENT_TIME}:segment_time_delta=0.5:segment_format=mp4:reset_timestamps=1:strftime=1:segment_format_options='movflags=$(segment_movflags)']${STAGEDIR}/${DEVICE_UUID}_video_%Y%m%d-%H%M%S.mp4|[f=rtsp:rtsp_transport=tcp:onfail=ignore]${RTSP_URL}"

ROTATE_ARGS=()
case "$VIDEO_ROTATE" in
    90|180|270) ROTATE_ARGS=(-metadata:s:v:0 "rotate=$VIDEO_ROTATE"); echo "Rotation metadata: $VIDEO_ROTATE" ;;
esac
echo "Video: ${VIDEO_SIZE} @ ${FRAMERATE} fps, MP4 movflags $(segment_movflags)"

if [ -z "$AUDIO_IN" ]; then
    # Video only
    capture_h264 --stream-to=- | ffmpeg \
      -loglevel error \
      -fflags +genpts \
      -f h264 \
      -framerate "$FRAMERATE" \
      -i - \
      -map 0:v \
      -c:v copy \
      -r "$FRAMERATE" \
      "${ROTATE_ARGS[@]}" \
      -f tee \
      "$TEE_OUT" &
else
    # Video + audio. Video keeps frame-count timestamps (as above); audio gets
    # sample-count timestamps, so both start at 0 when ffmpeg starts reading.
    # (Wall-clock timestamps do not work on the raw H.264 pipe.) AUDIO_OFFSET_MS
    # corrects the fixed delay measured with a clap test. The clocks drift about
    # 0.2 s per hour, which is negligible within one segment.
    #
    # The audio is read by arecord into a FIFO: ffmpeg 4.3's ALSA input fails on
    # the I2S voiceHAT card ("ALSA read error: Cannot allocate memory") while
    # arecord reads it fine. A 1 s ALSA buffer covers ffmpeg's start-up.
    AUDIO_OFFSET_S=$(awk -v ms="$AUDIO_OFFSET_MS" 'BEGIN { printf "%.3f", ms / 1000 }')
    AUDIO_FIFO="$ERROR_DIR/audio.fifo"
    rm -f "$AUDIO_FIFO"; mkfifo "$AUDIO_FIFO"
    arecord -q -D "$AUDIO_IN" -c "$AUDIO_CHANNELS" -r "$AUDIO_RATE" -f "$AUDIO_FMT" \
        -t raw -B 1000000 "$AUDIO_FIFO" &
    ARECORD_PID=$!
    capture_h264 --stream-to=- | ffmpeg \
      -loglevel error \
      -fflags +genpts \
      -thread_queue_size 512 \
      -f h264 \
      -framerate "$FRAMERATE" \
      -i - \
      -thread_queue_size 1024 \
      -f "$(echo "$AUDIO_FMT" | tr 'A-Z' 'a-z' | tr -d _)" -ar "$AUDIO_RATE" -ac "$AUDIO_CHANNELS" \
      -i "$AUDIO_FIFO" \
      -map 0:v -map 1:a \
      -c:v copy \
      -r "$FRAMERATE" \
      -af "asetpts=N/SR/TB+${AUDIO_OFFSET_S}/TB,$(audio_filter)" \
      -c:a aac -b:a "$AUDIO_BITRATE" -ar "$AUDIO_RATE" -ac 1 \
      "${ROTATE_ARGS[@]}" \
      -f tee \
      "$TEE_OUT" &
fi

FFMPEG_PID=$!

validate_loop &
VALIDATOR_PID=$!

# Gain lock: AE at minimum EV drives gain to its minimum, then switching to
# manual freezes that known value (bcm2835-v4l2 has no gain control).
# Exposure is re-applied afterwards since the mode switch may reset it.
gain_lock() {
    sleep 1
    v4l2-ctl -d "$VIDEO_DEVICE" -c auto_exposure_bias=0
    v4l2-ctl -d "$VIDEO_DEVICE" -c auto_exposure=0
    sleep 4
    v4l2-ctl -d "$VIDEO_DEVICE" -c auto_exposure=1
    v4l2-ctl -d "$VIDEO_DEVICE" -c auto_exposure_bias=12
    apply_camera_config
    echo "Gain lock complete."
}
# Auto exposure keeps adjusting gain, so there is nothing to lock. Under
# libcamera, manual mode already fixes gain at 1.0 on the command line.
if [ "$CAMERA_STACK" = "libcamera" ]; then
    :
elif [ "$(read_exposure_mode)" = 1 ]; then
    gain_lock &
else
    echo "Auto exposure on, gain lock skipped."
fi

# The first segment only reaches OUTDIR after SEGMENT_TIME plus validator lag,
# which is longer than WatchdogSec=60. Seed the marker so startup gets a grace
# period (the check below allows 2 min) instead of being killed before then.
touch "$READY_MARKER"

# Watchdog pinger: heartbeat only while segments are written and reach OUTDIR
(
  while sleep 10; do
    RECENT_VIDEOS=$(find "$STAGEDIR" -maxdepth 1 -name "${DEVICE_UUID}_video_*.mp4" -mmin -1 2>/dev/null | wc -l)

    # The validator touches this marker each time it moves a segment to OUTDIR
    READY_RECENT=$(find "$READY_MARKER" -mmin -2 2>/dev/null | wc -l)

    if [ "$RECENT_VIDEOS" -gt 0 ] && [ "$READY_RECENT" -gt 0 ]; then
        systemd-notify WATCHDOG=1 || true
    elif [ "$RECENT_VIDEOS" -eq 0 ]; then
        # ffmpeg is stuck: no heartbeat, systemd restarts the service
        echo "Watchdog Blocked: No new video data written to $STAGEDIR in the last 60s!"
    else
        # Validator is dead, stuck, or rejecting every segment
        echo "Watchdog Blocked: No segment moved to $OUTDIR in the last 60s!"
    fi
  done
) &
WATCHDOG_PID=$!

wait $FFMPEG_PID
PIPE_STATUS=$?

kill $WATCHDOG_PID $VALIDATOR_PID $ARECORD_PID 2>/dev/null
echo "Recording stopped unexpectedly (capture pipeline exit status ${PIPE_STATUS})."
# The recorder should never end on its own. Exit non-zero so systemd logs a
# failure and applies its restart limits.
exit 1
