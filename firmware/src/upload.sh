#!/bin/bash
# Uploads finished segments to the local server with rsync over ssh.
# New segments go straight from RAM (/dev/shm); while the server is unreachable
# they spill to the SD backlog, which drains oldest first once it is back.

if [ -z "${DEVICE_UUID:-}" ]; then
    echo "ERROR: DEVICE_UUID not set (expected in /etc/technical-head/.env)" >&2
    exit 1
fi

# --- CONFIG ---
QUEUE_DIR="/dev/shm"
BACKLOG_DIR="/var/lib/technical-head/backlog"
UNSYNC_DIR="/var/lib/technical-head/unsync"
NTP_SYNC_FILE="/run/systemd/timesync/synchronized"
# Files kept in RAM while a batch uploads; the rest move to the SD backlog (uploaded
# oldest first). Raise it while a large backlog drains, so new files are not pushed
# behind it. Each 10 s file is about 2 MB of /dev/shm.
MAX_RAM_FILES="${UPLOAD_MAX_RAM_FILES:-3}"
case "$MAX_RAM_FILES" in ''|*[!0-9]*) MAX_RAM_FILES=3 ;; esac
UPLOAD_BATCH_SIZE=5
SCAN_INTERVAL=2
OFFLINE_GRACE=60   # seconds offline before RAM files are moved to disk
PAUSE_FILE="$QUEUE_DIR/upload_paused"   # set by fleet-agent; holds the auto-resume epoch
# A paused upload resumes early once the SD card is this full, so unsent files
# are never deleted by the 85 % cleanup while someone forgot to press Resume.
PAUSE_RESUME_SD_PCT="${UPLOAD_PAUSE_RESUME_SD_PCT:-70}"
case "$PAUSE_RESUME_SD_PCT" in ''|*[!0-9]*) PAUSE_RESUME_SD_PCT=70 ;; esac

SOCKET="$HOME/.ssh/ctl/my-sync-session"
SOCKET_DIR=$(dirname "$SOCKET")
mkdir -p "$SOCKET_DIR" "$QUEUE_DIR" "$BACKLOG_DIR" "$UNSYNC_DIR"

# No -z: MP4 is already compressed, compression only costs CPU on the Pi.
RSYNC_OPTS="-a --remove-source-files --timeout=15"
# One shared ssh connection for all transfers
SSH_OPTS="-o ControlMaster=auto -o ControlPath=$SOCKET -o ConnectTimeout=10 -o ControlPersist=10m -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=5 -o ServerAliveCountMax=3"

# File checksums: <file>.sha256 holds the SHA-256 of <file>. It is
# written right before the upload and sent just BEFORE the videos (rsync sorts
# its file list, so it is a separate run); the server checks every file
# against it before joining. Sent checksum files are removed here like the
# videos (--remove-source-files); on a failure they are deleted again.

# send_checksums file...: write and send the .sha256 of each file. Never fails
# the batch: a video without a checksum is still uploaded (the server waits a
# bit for it, then accepts the video and logs that it had none).
send_checksums() {
    local f sums=()
    for f in "$@"; do
        if nice -n 10 sha256sum "$f" 2>/dev/null | cut -d' ' -f1 > "$f.sha256.tmp" \
                && [ -s "$f.sha256.tmp" ]; then
            mv -f "$f.sha256.tmp" "$f.sha256" && sums+=("$f.sha256")
        else
            rm -f "$f.sha256.tmp"
            echo "[$(date)] WARN: no checksum for $(basename "$f")"
        fi
    done
    [ ${#sums[@]} -gt 0 ] || return 0
    run_with_watchdog rsync $RSYNC_OPTS -e "ssh $SSH_OPTS" "${sums[@]}" "${ENDPOINT_SERVER}:${ENDPOINT_DIR}/" \
        || echo "[$(date)] WARN: checksum upload failed, sending the videos anyway"
    return 0
}

drop_checksums() {
    local f
    for f in "$@"; do rm -f "$f.sha256" "$f.sha256.tmp"; done
}

# Device events for the server's event history. Spool files in EVENTS_DIR
# (written by health-agent and record.sh) are renamed to *.sending, so new events
# start a new file, and sent to <endpoint>/.events/ at most every EVENTS_INTERVAL s.
# The server (head_telemetry.py) stores them per device and day.
EVENTS_DIR="${THC_EVENTS_DIR:-/var/lib/technical-head/events}"
EVENTS_INTERVAL=30
NEXT_EVENTS_SEND=0
BACKUP_PAUSE_SINCE=""

send_events() {
    [ "$(date +%s)" -ge "$NEXT_EVENTS_SEND" ] || return 0
    NEXT_EVENTS_SEND=$(( $(date +%s) + EVENTS_INTERVAL ))
    [ -d "$EVENTS_DIR" ] || return 0
    local f base files=()
    for f in "$EVENTS_DIR"/*.jsonl; do
        [ -s "$f" ] || continue
        base=$(basename "$f" .jsonl)
        mv -n "$f" "$EVENTS_DIR/$base.$(date +%s%N).sending" 2>/dev/null || true
    done
    for f in "$EVENTS_DIR"/*.sending; do
        [ -e "$f" ] && files+=("$f")
    done
    [ ${#files[@]} -gt 0 ] || return 0
    if run_with_watchdog rsync $RSYNC_OPTS -e "ssh $SSH_OPTS" "${files[@]}" "${ENDPOINT_SERVER}:${ENDPOINT_DIR}/.events/"; then
        echo "[$(date)] Sent ${#files[@]} event file(s) to the server"
    else
        echo "[$(date)] Event upload failed, will retry"
    fi
    return 0
}

# Leftover checksum files whose video is gone (e.g. after a crash)
for f in "$QUEUE_DIR" "$BACKLOG_DIR" "$UNSYNC_DIR"; do
    for c in "$f"/"${DEVICE_UUID}"_video_*.mp4.sha256*; do
        [ -e "$c" ] || continue
        [ -e "${c%.sha256*}" ] || rm -f "$c"
    done
done

echo "Uploader started"

REAL_SYNC_EPOCH=0
NTP_SYNCED=0
PRESYNC_PENDING=0
POST_SYNC_FIRST=""
[ -f "$NTP_SYNC_FILE" ] && NTP_SYNCED=1

# The NTP sync file's birth time is the boundary for pre-sync files
NTP_SYNC_EPOCH=$(stat -c%W "$NTP_SYNC_FILE" 2>/dev/null || echo 0)

# set PRESYNC_PENDING and REAL_SYNC_EPOCH if there are files that need correction
if [ "$NTP_SYNCED" -eq 1 ] && [ "$NTP_SYNC_EPOCH" -gt 0 ]; then
    # Quarantine files from QUEUE_DIR whose timestamp predates NTP sync
    for f in "$QUEUE_DIR"/"${DEVICE_UUID}"_video_*.mp4; do
        [ -f "$f" ] || continue
        _ts=$(basename "$f" | grep -oP '\d{8}-\d{6}')
        [ -z "$_ts" ] && continue
        _ep=$(date -d "${_ts:0:4}-${_ts:4:2}-${_ts:6:2} ${_ts:9:2}:${_ts:11:2}:${_ts:13:2}" +%s 2>/dev/null)
        [ -n "$_ep" ] && [ "$_ep" -lt "$NTP_SYNC_EPOCH" ] && mv -n "$f" "$UNSYNC_DIR/"
    done

    # If any files need correction (in UNSYNC_DIR now), enter presync mode
    if find "$UNSYNC_DIR" -maxdepth 1 -name "${DEVICE_UUID}_video_*.mp4" 2>/dev/null | grep -q .; then
        PRESYNC_PENDING=1
        REAL_SYNC_EPOCH="$NTP_SYNC_EPOCH"
    fi
fi

rename_to_ts() {
    local f="$1" dest_dir="$2" new_epoch="$3"
    local new_ts new_name old_name

    new_ts=$(date -d "@$new_epoch" +%Y%m%d-%H%M%S)
    new_name="${DEVICE_UUID}_video_${new_ts}.mp4"
    old_name=$(basename "$f")

    mv -n "$f" "$dest_dir/$new_name"
    echo "[$(date)] Renamed: $old_name -> $new_name"
}

cleanup() {
    # Stopping (shutdown, reboot, service stop): files still in RAM would be
    # lost, so move them to the SD card. They upload after the next start.
    save_ram_on_exit
    echo "[$(date)] Closing SSH connection..."
    ssh -O exit -o ControlPath="$SOCKET" "$ENDPOINT_SERVER" 2>/dev/null
    exit 0
}

save_ram_on_exit() {
    local f n=0 dest="$BACKLOG_DIR"
    [ "$NTP_SYNCED" -eq 1 ] || dest="$UNSYNC_DIR"
    if [ "$NTP_SYNCED" -eq 1 ] && declare -F evict_ram_to_disk >/dev/null; then
        evict_ram_to_disk
    else
        for f in "$QUEUE_DIR"/"${DEVICE_UUID}"_video_*.mp4; do
            [ -f "$f" ] || break
            mv -n "$f" "$dest/" && n=$((n + 1))
        done
        [ "$n" -gt 0 ] && echo "[$(date)] Moved $n RAM file(s) to disk"
    fi
    # checksum sidecars travel with their video
    for f in "$QUEUE_DIR"/"${DEVICE_UUID}"_video_*.mp4.sha256; do
        [ -f "$f" ] || break
        [ -f "$BACKLOG_DIR/$(basename "${f%.sha256}")" ] && mv -n "$f" "$BACKLOG_DIR/"
        [ -f "$UNSYNC_DIR/$(basename "${f%.sha256}")" ] && mv -n "$f" "$UNSYNC_DIR/"
    done
    sync
}
trap cleanup SIGINT SIGTERM

# Run a command while pinging the systemd watchdog, so a slow but progressing
# transfer (e.g. weak wifi) is not killed. rsync/ssh timeouts still end a hung run.
run_with_watchdog() {
    "$@" &
    local cmd_pid=$! pinger_pid rc
    (
        while kill -0 "$cmd_pid" 2>/dev/null; do
            systemd-notify WATCHDOG=1 || true
            sleep 10
        done
    ) &
    pinger_pid=$!
    wait "$cmd_pid"
    rc=$?
    kill "$pinger_pid" 2>/dev/null
    wait "$pinger_pid" 2>/dev/null
    return $rc
}

LAST_BACKLOG_STATUS="unknown"
SERVER_OFFLINE=1
OFFLINE_SINCE=$(date +%s)

mark_offline() {
    SERVER_OFFLINE=1
    [ -z "$OFFLINE_SINCE" ] && OFFLINE_SINCE=$(date +%s)
}

# Move the oldest RAM files to disk (all if no count given).
# Pre-sync files go to UNSYNC_DIR so the anchor pass can still rename them.
evict_ram_to_disk() {
    local limit="${1:-0}" n=0 f _ts _ep dest
    for f in "$QUEUE_DIR"/"${DEVICE_UUID}"_video_*.mp4; do
        [ -f "$f" ] || break
        [ "$limit" -gt 0 ] && [ "$n" -ge "$limit" ] && break
        dest="$BACKLOG_DIR"
        if [ "$PRESYNC_PENDING" -eq 1 ]; then
            _ts=$(basename "$f" | grep -oP '\d{8}-\d{6}')
            if [ -n "$_ts" ]; then
                _ep=$(date -d "${_ts:0:4}-${_ts:4:2}-${_ts:6:2} ${_ts:9:2}:${_ts:11:2}:${_ts:13:2}" +%s 2>/dev/null)
                [ -n "$_ep" ] && [ "$_ep" -lt "$REAL_SYNC_EPOCH" ] && dest="$UNSYNC_DIR"
            fi
        fi
        mv -n "$f" "$dest/" && n=$((n + 1))
    done
    [ "$n" -gt 0 ] && echo "[$(date)] Moved $n RAM file(s) to disk"
    return 0
}

while true; do
    systemd-notify WATCHDOG=1 || true

    # Disk cleanup (oldest backlog/unsync files) is handled by health-agent

    # 0 NTP SYNC GATE
    if [ "$NTP_SYNCED" -eq 0 ]; then
        if [ ! -f "$NTP_SYNC_FILE" ]; then
            echo "[$(date)] NTP not synced. Waiting..."

            # Hold RAM files back: their names may carry a wrong time
            for f in "$QUEUE_DIR"/"${DEVICE_UUID}"_video_*.mp4; do
                [ -f "$f" ] || continue
                lsof "$f" >/dev/null 2>&1 && continue
                mv -n "$f" "$UNSYNC_DIR/"
            done

            # Tell the server a backlog exists, so it does not join yet
            presync_count=$(find "$UNSYNC_DIR" -maxdepth 1 -name "${DEVICE_UUID}_video_*.mp4" 2>/dev/null | wc -l)
            if [ "$presync_count" -gt 0 ]; then
                echo "true" > "$QUEUE_DIR/backlog_status.txt"
                run_with_watchdog rsync $RSYNC_OPTS -e "ssh $SSH_OPTS" \
                    "$QUEUE_DIR/backlog_status.txt" \
                    "${ENDPOINT_SERVER}:${ENDPOINT_DIR}/backlog_status.txt" || true
            fi

            sleep "$SCAN_INTERVAL"
            continue
        fi

        # Sync just happened: record real epoch for straggler classification
        REAL_SYNC_EPOCH=$(date +%s)
        NTP_SYNCED=1
        PRESYNC_PENDING=1
        echo "[$(date)] NTP synced. Waiting for anchor file..."
        # Fall through to normal upload this iteration
    fi

    # ANCHOR PASS: once the first post-sync file is uploaded, back-calculate all pre-sync timestamps
    if [ "$PRESYNC_PENDING" -eq 1 ] && [ -n "$POST_SYNC_FIRST" ]; then
        systemd-notify WATCHDOG=1 || true
        echo "[$(date)] Anchor: $POST_SYNC_FIRST"

        anchor_ts=$(echo "$POST_SYNC_FIRST" | grep -oP '\d{8}-\d{6}')
        anchor_date="${anchor_ts:0:8}"
        anchor_epoch=$(date -d "${anchor_ts:0:4}-${anchor_ts:4:2}-${anchor_ts:6:2} ${anchor_ts:9:2}:${anchor_ts:11:2}:${anchor_ts:13:2}" +%s 2>/dev/null)

        # Collect files with wrong timestamps: those whose epoch is before REAL_SYNC_EPOCH.
        # Includes UNSYNC_DIR files and QUEUE_DIR stragglers (segments recorded before
        # the sync that reached QUEUE_DIR late, after validation by record.sh).
        # Files created after NTP sync are left untouched.
        UNSYNC_FILES=()
        # All files in UNSYNC_DIR are pre-sync by definition (quarantined there because
        # of wrong timestamps), so they are all collected without a re-check.
        for f in "$UNSYNC_DIR"/"${DEVICE_UUID}"_video_*.mp4; do
            [ -f "$f" ] || continue
            UNSYNC_FILES+=("$f")
        done
        for f in "$QUEUE_DIR"/"${DEVICE_UUID}"_video_*.mp4; do
            systemd-notify WATCHDOG=1 || true
            [ -f "$f" ] || continue
            lsof "$f" >/dev/null 2>&1 && continue
            _ts=$(basename "$f" | grep -oP '\d{8}-\d{6}')
            [ -z "$_ts" ] && continue
            _ep=$(date -d "${_ts:0:4}-${_ts:4:2}-${_ts:6:2} ${_ts:9:2}:${_ts:11:2}:${_ts:13:2}" +%s 2>/dev/null)
            [ -n "$_ep" ] && [ "$_ep" -lt "$REAL_SYNC_EPOCH" ] && UNSYNC_FILES+=("$f")
        done

        M=${#UNSYNC_FILES[@]}
        echo "[$(date)] Renaming $M unsync file(s) based on anchor..."

        if [ "$M" -gt 0 ]; then
            mapfile -t UNSYNC_FILES < <(printf '%s\n' "${UNSYNC_FILES[@]}" | awk -F/ '{print $NF"\t"$0}' | sort | cut -f2-)

            latest_f="${UNSYNC_FILES[$((M-1))]}"
            latest_ts=$(basename "$latest_f" | grep -oP '\d{8}-\d{6}')
            latest_epoch=$(date -d "${latest_ts:0:4}-${latest_ts:4:2}-${latest_ts:6:2} ${latest_ts:9:2}:${latest_ts:11:2}:${latest_ts:13:2}" +%s 2>/dev/null)

            # Find the earliest correctly-timestamped file (epoch >= REAL_SYNC_EPOCH)
            # to use as reference, so the last bad file lands 10s before it.
            # Only QUEUE_DIR: UNSYNC_DIR files are all pre-sync by definition
            # and can never satisfy the >= REAL_SYNC_EPOCH condition.
            ref_epoch=""
            for f in "$QUEUE_DIR"/"${DEVICE_UUID}"_video_*.mp4; do
                systemd-notify WATCHDOG=1 || true
                [ -f "$f" ] || continue
                lsof "$f" >/dev/null 2>&1 && continue
                _ts=$(basename "$f" | grep -oP '\d{8}-\d{6}')
                [ -z "$_ts" ] && continue
                _cur_ep=$(date -d "${_ts:0:4}-${_ts:4:2}-${_ts:6:2} ${_ts:9:2}:${_ts:11:2}:${_ts:13:2}" +%s 2>/dev/null)
                if [ -n "$_cur_ep" ] && [ "$_cur_ep" -ge "$REAL_SYNC_EPOCH" ]; then
                    ref_epoch="$_cur_ep"
                    break
                fi
            done

            if [ -n "$ref_epoch" ]; then
                delta=$(( ref_epoch - 10 - latest_epoch ))
                echo "[$(date)] Delta: ${delta}s (ref=$ref_epoch - 10 - latest_bad=$latest_epoch)"
            else
                delta=$(( anchor_epoch - 10 - latest_epoch ))
                echo "[$(date)] Delta: ${delta}s (anchor=$anchor_epoch - 10 - latest_bad=$latest_epoch)"
            fi

            for f in "${UNSYNC_FILES[@]}"; do
                systemd-notify WATCHDOG=1 || true
                _ts=$(basename "$f" | grep -oP '\d{8}-\d{6}')
                _orig_ep=$(date -d "${_ts:0:4}-${_ts:4:2}-${_ts:6:2} ${_ts:9:2}:${_ts:11:2}:${_ts:13:2}" +%s 2>/dev/null)
                new_epoch=$(( _orig_ep + delta ))
                if [[ "$f" == "$QUEUE_DIR"/* ]]; then
                    rename_to_ts "$f" "$QUEUE_DIR" "$new_epoch"
                else
                    rename_to_ts "$f" "$BACKLOG_DIR" "$new_epoch"
                fi
            done
        fi

        PRESYNC_PENDING=0
        LAST_BACKLOG_STATUS="unknown"
    fi

    # 1 RAM MANAGEMENT (SPILLOVER), only after NTP synced
    current_ram=$(ls -1 "$QUEUE_DIR"/"${DEVICE_UUID}"_video_*.mp4 2>/dev/null | wc -l)
    if [ "$current_ram" -gt "$MAX_RAM_FILES" ]; then
        evict_ram_to_disk $((current_ram - MAX_RAM_FILES))
    fi

    # Server offline longer than the grace period: persist RAM queue to disk
    if [ "$SERVER_OFFLINE" -eq 1 ] && [ -n "$OFFLINE_SINCE" ] \
        && [ $(( $(date +%s) - OFFLINE_SINCE )) -ge "$OFFLINE_GRACE" ]; then
        evict_ram_to_disk
    fi

    # Skip uploads if server has set the pause flag (cleared on reboot or service restart)
    # Pause ends by itself: at the end time in the flag (fleet-agent writes it,
    # default 30 min) or early when the SD card reaches PAUSE_RESUME_SD_PCT.
    if [ -f "$PAUSE_FILE" ]; then
        resume_why=""
        pause_until=$(head -c 20 "$PAUSE_FILE" 2>/dev/null | tr -cd '0-9')
        if [ -n "$pause_until" ] && [ "$(date +%s)" -ge "$pause_until" ]; then
            resume_why="pause time is over"
        else
            sd_pct=$(df --output=pcent "$BACKLOG_DIR" 2>/dev/null | tail -1 | tr -cd '0-9')
            if [ -n "$sd_pct" ] && [ "$sd_pct" -ge "$PAUSE_RESUME_SD_PCT" ]; then
                resume_why="SD card at ${sd_pct}%"
            fi
        fi
        if [ -n "$resume_why" ]; then
            rm -f "$PAUSE_FILE"
            echo "[$(date)] Upload resumed by itself: $resume_why"
        else
            [ -z "$PAUSE_LOGGED" ] && echo "[$(date)] Upload paused by server. Skipping upload."
            PAUSE_LOGGED=1
            sleep "$SCAN_INTERVAL"
            continue
        fi
    fi
    PAUSE_LOGGED=""

    # On the backup battery: keep recording, pause uploads to save
    # power. Files wait (RAM, then SD after OFFLINE_GRACE) and go once the main
    # battery is back. health-agent sets/clears the flag.
    if [ -f "/dev/shm/thc/on_backup_battery" ]; then
        if [ -z "$BACKUP_PAUSE_SINCE" ]; then
            BACKUP_PAUSE_SINCE=$(date +%s)
            echo "[$(date)] On the backup battery: uploads paused"
            # Tell the server files are held back, so it does not close the
            # joined file early (one tiny transfer)
            echo "true" > "$QUEUE_DIR/backlog_status.txt"
            run_with_watchdog rsync $RSYNC_OPTS -e "ssh $SSH_OPTS" "$QUEUE_DIR/backlog_status.txt" \
                "${ENDPOINT_SERVER}:${ENDPOINT_DIR}/backlog_status.txt" || true
            LAST_BACKLOG_STATUS="unknown"
        fi
        sleep "$SCAN_INTERVAL"
        continue
    elif [ -n "$BACKUP_PAUSE_SINCE" ]; then
        echo "[$(date)] Main battery back: uploads resume"
        BACKUP_PAUSE_SINCE=""
    fi

    # PRE-FLIGHT CHECK (Only runs if previously failed)
    if [ "$SERVER_OFFLINE" -eq 1 ]; then
        SERVER_HOST="${ENDPOINT_SERVER#*@}"
        if ! ping -4 -c 1 -W 2 "$SERVER_HOST" >/dev/null 2>&1; then
            echo "[$(date)] Server $SERVER_HOST is still offline. Skipping upload attempts."
            sleep "$SCAN_INTERVAL"
            continue
        else
            echo "[$(date)] Server $SERVER_HOST is back online."
            SERVER_OFFLINE=0
        fi
    fi

    # 2 SYNC BACKLOG STATE (Metadata)
    current_backlog=$(ls -1 "$BACKLOG_DIR"/"${DEVICE_UUID}"_video_*.mp4 2>/dev/null | wc -l)
    new_status=$([ "$current_backlog" -gt 0 ] && echo "true" || echo "false")

    if [ "$new_status" != "$LAST_BACKLOG_STATUS" ]; then
        echo "$new_status" > "$QUEUE_DIR/backlog_status.txt"
        if run_with_watchdog rsync $RSYNC_OPTS -e "ssh $SSH_OPTS" "$QUEUE_DIR/backlog_status.txt" "${ENDPOINT_SERVER}:${ENDPOINT_DIR}/backlog_status.txt"; then
            LAST_BACKLOG_STATUS="$new_status"
            OFFLINE_SINCE=""
        else
            mark_offline
            sleep "$SCAN_INTERVAL"
            continue
        fi
    fi

    # 2b DEVICE EVENTS (event history on the server)
    send_events

    # 3 UPLOAD FROM RAM (BATCH)
    BATCH_RAM=()
    for f in "$QUEUE_DIR"/"${DEVICE_UUID}"_video_*.mp4; do
        [ -e "$f" ] || break
        systemd-notify WATCHDOG=1 || true

        # While waiting for the anchor, hold straggler files: they are renamed soon
        if [ "$PRESYNC_PENDING" -eq 1 ]; then
            _ts=$(basename "$f" | grep -oP '\d{8}-\d{6}')
            if [ -n "$_ts" ]; then
                _ep=$(date -d "${_ts:0:4}-${_ts:4:2}-${_ts:6:2} ${_ts:9:2}:${_ts:11:2}:${_ts:13:2}" +%s 2>/dev/null)
                [ -n "$_ep" ] && [ "$_ep" -lt "$REAL_SYNC_EPOCH" ] && continue
            fi
        fi

        # Segments are validated (ffprobe) by record.sh before being moved here
        BATCH_RAM+=("$f")
        [ ${#BATCH_RAM[@]} -ge "$UPLOAD_BATCH_SIZE" ] && break
    done

    UPLOAD_FAILED=0
    if [ ${#BATCH_RAM[@]} -gt 0 ]; then
        FIRST_FILE=$(basename "${BATCH_RAM[0]}")
        LAST_FILE=$(basename "${BATCH_RAM[-1]}")
        echo "[$(date)] Batch Uploading ${#BATCH_RAM[@]} files from RAM: $FIRST_FILE -> $LAST_FILE"
        send_checksums "${BATCH_RAM[@]}"
        if run_with_watchdog rsync $RSYNC_OPTS -e "ssh $SSH_OPTS" "${BATCH_RAM[@]}" "${ENDPOINT_SERVER}:${ENDPOINT_DIR}/"; then
            echo "[$(date)] ✓ RAM Batch OK"
            OFFLINE_SINCE=""
            date +%s > "$QUEUE_DIR/last_upload_epoch"
            # Update pointer to the last file in the successful batch
            LAST_FILE=$(basename "${BATCH_RAM[-1]}")
            echo "$LAST_FILE" > "$QUEUE_DIR/recent_file.txt"
            run_with_watchdog rsync $RSYNC_OPTS -e "ssh $SSH_OPTS" "${QUEUE_DIR}/recent_file.txt" "${ENDPOINT_SERVER}:${ENDPOINT_DIR}/recent_file.txt" || true
            # Record the first post-sync filename as anchor candidate
            if [ "$PRESYNC_PENDING" -eq 1 ] && [ -z "$POST_SYNC_FIRST" ]; then
                POST_SYNC_FIRST="$(basename "${BATCH_RAM[0]}")"
            fi
        else
            echo "[$(date)] ✗ RAM Batch FAILED"
            drop_checksums "${BATCH_RAM[@]}"
            UPLOAD_FAILED=1
            mark_offline
        fi
    fi

    # 4 UPLOAD FROM BACKLOG (BATCH)
    SKIP_SLEEP=0
    # Skip backlog if network just failed or we need to prioritize new RAM files
    current_ram=$(ls -1 "$QUEUE_DIR"/"${DEVICE_UUID}"_video_*.mp4 2>/dev/null | wc -l)
    if [ "$UPLOAD_FAILED" -eq 0 ] && [ "$current_ram" -lt 2 ]; then
        BATCH_BACKLOG=()
        for f in "$BACKLOG_DIR"/"${DEVICE_UUID}"_video_*.mp4; do
            [ -e "$f" ] || break
            systemd-notify WATCHDOG=1 || true

            # Segments were already validated by record.sh before reaching here
            BATCH_BACKLOG+=("$f")
            # Limit backlog batch size to avoid long hangs
            [ ${#BATCH_BACKLOG[@]} -ge "$UPLOAD_BATCH_SIZE" ] && break
        done

        if [ ${#BATCH_BACKLOG[@]} -gt 0 ]; then
            FIRST_FILE=$(basename "${BATCH_BACKLOG[0]}")
            LAST_FILE=$(basename "${BATCH_BACKLOG[-1]}")
            echo "[$(date)] Batch Uploading ${#BATCH_BACKLOG[@]} files from Backlog: $FIRST_FILE -> $LAST_FILE"
            send_checksums "${BATCH_BACKLOG[@]}"
            if run_with_watchdog rsync $RSYNC_OPTS -e "ssh $SSH_OPTS" "${BATCH_BACKLOG[@]}" "${ENDPOINT_SERVER}:${ENDPOINT_DIR}/"; then
                echo "[$(date)] ✓ Backlog Batch OK"
                OFFLINE_SINCE=""
                date +%s > "$QUEUE_DIR/last_upload_epoch"
                # More backlog waiting: loop again immediately
                if [ -n "$(ls -1 "$BACKLOG_DIR"/"${DEVICE_UUID}"_video_*.mp4 2>/dev/null | head -n1)" ]; then
                    SKIP_SLEEP=1
                fi
            else
                echo "[$(date)] ✗ Backlog Batch FAILED"
                drop_checksums "${BATCH_BACKLOG[@]}"
                mark_offline
            fi
        fi
    fi

    # Logic to skip sleep if we finished a backlog batch but fresh RAM files arrived
    current_ram=$(ls -1 "$QUEUE_DIR"/"${DEVICE_UUID}"_video_*.mp4 2>/dev/null | wc -l)
    if [ "$current_ram" -lt 2 ] && [ "$SKIP_SLEEP" -ne 1 ]; then
        sleep "$SCAN_INTERVAL"
    fi
done
