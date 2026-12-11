#!/bin/bash
# libcamera capture for record.sh (sourced when CAMERA_STACK=libcamera).
#
# Records to the same requirements as the legacy v4l2 path (size, frame rate,
# bitrate, H.264 with SPS/PPS on every keyframe); only exposure differs: auto
# exposure is the libcamera AGC, driven by a tuning file generated from the
# system tuning of the detected sensor (ov5647.json or imx708.json) with the
# shutter capped at ae_max_shutter_ms.
#
# IMX708 (Camera Module 3) only: the lens is driven by the autofocus motor.
# lens_position=-1 (default) = continuous autofocus. A value >= 0 locks the lens
# instead (dioptres = 1 / distance in m; 2.0 = 50 cm, 0 = infinity).
#
# ae_max_shutter_ms=0 skips the generated tuning file and uses libcamera's stock
# ov5647 tuning unchanged (the camera's own auto exposure).
#
# Settings are read from the same $CONFIG_DIR/<name>.txt files as the legacy
# path, in v4l2 units, and converted to libcamera-vid options. libcamera-vid
# cannot change them while running, so fleet_agent restarts the recorder.
# Not supported by libcamera-vid here (saved values are ignored): iso, iso_auto,
# exposure_dynamic_framerate (frame rate is always fixed), scene_mode,
# image_stabilization, color_effects, color_effects_cbcr, power_line_frequency,
# min_qp, max_qp.
#
# Needs the libcamera camera stack: camera_auto_detect=1 and no start_x=1 in
# /boot/config.txt.

# Sensor from the device tree (fast, works while the camera is idle): imx708 or ov5647
libcamera_sensor() {
    local node
    node=$(find /proc/device-tree/soc -maxdepth 4 \( -name 'imx708@*' -o -name 'ov5647@*' \) 2>/dev/null | head -n1)
    node=${node##*/}
    echo "${CAMERA_SENSOR:-${node%%@*}}"
}
LIBCAMERA_SENSOR=$(libcamera_sensor)
LIBCAMERA_SENSOR=${LIBCAMERA_SENSOR:-ov5647}
LIBCAMERA_TUNING_FILE="/dev/shm/${LIBCAMERA_SENSOR}-technical-head.json"
LIBCAMERA_ARGS=()

# Saved value, or the fallback when none was saved
libcamera_setting() {
    local value=""
    { read -r value < "$CONFIG_DIR/$1.txt"; } 2>/dev/null || true
    echo "${value:-$2}"
}

# awk float math: libcamera_calc '<expression in v>' <value>
libcamera_calc() {
    awk -v v="$2" "BEGIN { printf \"%.3f\", $1 }"
}

libcamera_base_tuning() {
    local f
    for f in "/usr/share/libcamera/ipa/rpi/vc4/${LIBCAMERA_SENSOR}.json" \
             "/usr/share/libcamera/ipa/raspberrypi/${LIBCAMERA_SENSOR}.json"; do
        [ -f "$f" ] && { echo "$f"; return 0; }
    done
    return 1
}

# Copy the system sensor tuning with the "normal" exposure mode capped at
# max_shutter_us, so auto exposure trades shutter for gain past that point
# instead of blurring motion, and gain capped at max_gain (stock is 8x), so in
# dim light the picture gets darker instead of noisier past that point.
libcamera_make_tuning() {
    local base="$1" max_shutter_us="$2" max_gain="$3"
    python3 - "$base" "$LIBCAMERA_TUNING_FILE" "$max_shutter_us" "$max_gain" <<'PY'
import json, sys
base, out, mx, mg = sys.argv[1], sys.argv[2], int(sys.argv[3]), float(sys.argv[4])
with open(base) as f:
    tuning = json.load(f)
algorithms = tuning["algorithms"] if isinstance(tuning, dict) and "algorithms" in tuning else None
agc = None
for algo in algorithms or []:
    if "rpi.agc" in algo:
        agc = algo["rpi.agc"]
if agc is None:
    sys.exit("rpi.agc not found in " + base)
# Newer files nest AGC settings per channel; patch every channel
for target in agc.get("channels", [agc]):
    target["exposure_modes"]["normal"] = {
        "shutter": [100, min(10000, mx), min(20000, mx), mx],
        "gain": [1.0, min(2.0, mg), min(4.0, mg), mg],
    }
with open(out, "w") as f:
    json.dump(tuning, f, indent=1)
PY
}

libcamera_build_args() {
    local frame_us=$((1000000 / FRAMERATE))
    local ae_mode max_ms max_us max_gain value base
    ae_mode=$(read_exposure_mode)

    LIBCAMERA_ARGS=(
        --nopreview -t 0 --codec h264
        --width "$VIDEO_WIDTH" --height "$VIDEO_HEIGHT" --framerate "$FRAMERATE"
        --bitrate "$(libcamera_setting bitrate "$VIDEO_BITRATE")"
        --intra "$(libcamera_setting i_frame_period "$FRAMERATE")"
        --inline
        --flush
    )

    if [ "$ae_mode" = 0 ] && [ "$(libcamera_setting ae_max_shutter_ms 33)" = 0 ]; then
        # 0 = the camera's own auto exposure: stock libcamera tuning, no limits changed
        LIBCAMERA_ARGS+=(--exposure normal)
        echo "Exposure mode: auto (stock libcamera tuning, default limits)"
        value=$(libcamera_setting exposure_bias 12)
        LIBCAMERA_ARGS+=(--ev "$(libcamera_calc '(v - 12) / 3' "$value")")
        case "$(libcamera_setting metering_mode 0)" in
            1) LIBCAMERA_ARGS+=(--metering centre) ;;
            2) LIBCAMERA_ARGS+=(--metering spot) ;;
            *) LIBCAMERA_ARGS+=(--metering average) ;;
        esac
    elif [ "$ae_mode" = 0 ]; then
        max_ms=$(libcamera_setting ae_max_shutter_ms 33)
        max_us=$((max_ms * 1000))
        [ "$max_us" -gt "$frame_us" ] && max_us=$frame_us
        max_gain=$(libcamera_setting ae_max_gain 8)
        if base=$(libcamera_base_tuning) && libcamera_make_tuning "$base" "$max_us" "$max_gain"; then
            LIBCAMERA_ARGS+=(--tuning-file "$LIBCAMERA_TUNING_FILE")
            echo "Exposure mode: auto (libcamera AGC, max shutter ${max_us} us, max gain ${max_gain}x)"
        else
            echo "WARN: could not build tuning file, auto exposure uses the stock ${LIBCAMERA_SENSOR} limits"
        fi
        LIBCAMERA_ARGS+=(--exposure normal)
        # exposure_bias: v4l2 index 0..24 in 1/3 EV steps, 12 = 0 EV
        value=$(libcamera_setting exposure_bias 12)
        LIBCAMERA_ARGS+=(--ev "$(libcamera_calc '(v - 12) / 3' "$value")")
        # metering_mode: 0=average 1=centre 2=spot 3=matrix
        case "$(libcamera_setting metering_mode 0)" in
            1) LIBCAMERA_ARGS+=(--metering centre) ;;
            2) LIBCAMERA_ARGS+=(--metering spot) ;;
            *) LIBCAMERA_ARGS+=(--metering average) ;;
        esac
    else
        # Manual: fixed shutter (v4l2 units are 100 us) at minimum gain, the
        # same result as the legacy gain lock
        value=$(libcamera_setting exposure 550)
        value=$((value * 100))
        [ "$value" -gt "$frame_us" ] && value=$frame_us
        LIBCAMERA_ARGS+=(--shutter "$value" --gain 1.0)
        echo "Exposure mode: manual (shutter ${value} us, gain 1.0)"
    fi

    # brightness 0..100 (50 = neutral) -> -1..1
    LIBCAMERA_ARGS+=(--brightness "$(libcamera_calc '(v - 50) / 50' "$(libcamera_setting brightness 60)")")
    # contrast, sharpness, saturation -100..100 (0 = neutral) -> 0..2 (1 = neutral)
    LIBCAMERA_ARGS+=(--contrast "$(libcamera_calc '1 + v / 100' "$(libcamera_setting contrast 50)")")
    LIBCAMERA_ARGS+=(--sharpness "$(libcamera_calc '1 + v / 100' "$(libcamera_setting sharpness 80)")")
    LIBCAMERA_ARGS+=(--saturation "$(libcamera_calc '1 + v / 100' "$(libcamera_setting saturation 0)")")

    # white_balance_preset (v4l2 menu) -> libcamera AWB mode; 0 = manual gains
    case "$(libcamera_setting white_balance_preset 1)" in
        0) LIBCAMERA_ARGS+=(--awbgains "$(libcamera_calc 'v / 1000' "$(libcamera_setting red_balance 1000)"),$(libcamera_calc 'v / 1000' "$(libcamera_setting blue_balance 1000)")") ;;
        2) LIBCAMERA_ARGS+=(--awb incandescent) ;;
        3|4) LIBCAMERA_ARGS+=(--awb fluorescent) ;;
        5) LIBCAMERA_ARGS+=(--awb tungsten) ;;
        6|7) LIBCAMERA_ARGS+=(--awb daylight) ;;
        8|9) LIBCAMERA_ARGS+=(--awb cloudy) ;;
        *) LIBCAMERA_ARGS+=(--awb auto) ;;
    esac

    # denoise: 0=auto 1=off 2=fast 3=hq (cdn_hq costs more ISP time, cleaner image)
    case "$(libcamera_setting denoise 0)" in
        1) LIBCAMERA_ARGS+=(--denoise off) ;;
        2) LIBCAMERA_ARGS+=(--denoise cdn_fast) ;;
        3)
            # On the Pi Zero 2 W at 1080p cdn_hq caps the camera at about 15 fps
            # whatever --framerate asks for, and the files are then stamped faster
            # than real time. Above the cap use cdn_fast.
            if [ "$FRAMERATE" -gt "${HQ_DENOISE_MAX_FPS:-15}" ]; then
                echo "Denoise: cdn_hq limits the camera to ~15 fps, using cdn_fast at ${FRAMERATE} fps" >&2
                LIBCAMERA_ARGS+=(--denoise cdn_fast)
            else
                LIBCAMERA_ARGS+=(--denoise cdn_hq)
            fi
            ;;
        *) LIBCAMERA_ARGS+=(--denoise auto) ;;
    esac

    # IMX708 autofocus motor: continuous AF by default;
    # lens_position >= 0 locks the lens (2.0 dioptres = 50 cm)
    if [ "$LIBCAMERA_SENSOR" = imx708 ]; then
        value=$(libcamera_setting lens_position -1)
        if [ "$value" = -1 ]; then
            LIBCAMERA_ARGS+=(--autofocus-mode continuous)
        else
            LIBCAMERA_ARGS+=(--autofocus-mode manual --lens-position "$value")
        fi
    fi

    [ "$(libcamera_setting horizontal_flip 0)" = 1 ] && LIBCAMERA_ARGS+=(--hflip)
    [ "$(libcamera_setting vertical_flip 0)" = 1 ] && LIBCAMERA_ARGS+=(--vflip)

    echo "Sensor: ${LIBCAMERA_SENSOR}"
    echo "libcamera-vid ${LIBCAMERA_ARGS[*]}"
}

# H.264 to stdout (pass -o - or -o <file>, plus e.g. --frames N)
libcamera_capture() {
    LIBCAMERA_LOG_LEVELS="*:WARN" libcamera-vid "${LIBCAMERA_ARGS[@]}" "$@"
}
