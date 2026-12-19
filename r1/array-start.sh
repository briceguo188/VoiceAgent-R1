#!/bin/sh
# Optional helper: start the stock R1 4-mic hardware AEC reader when the
# speaker service is currently running on the software-AEC fallback path.
#
# Usage:
#   ./r1/array-start.sh <adb-serial-or-ip:port>
#   R1_DEVICE=<adb-serial-or-ip:port> ./r1/array-start.sh
set -eu

target="${1:-${R1_DEVICE:-}}"
if [ -z "$target" ]; then
    echo "Usage: $0 <adb-serial>" >&2
    exit 2
fi

adb="${ADB:-adb}"
if [ "$("$adb" -s "$target" get-state 2>/dev/null || true)" != device ]; then
    case "$target" in
        *:*)
            "$adb" disconnect "$target" >/dev/null 2>&1 || true
            "$adb" connect "$target" >/dev/null
            ;;
    esac
fi

"$adb" -s "$target" shell '
state=$(dumpsys activity service local.voice.r1/.Speaker | grep R1STATE)
case "$state" in *mic=sw-aec*) ;; *) exit 0 ;; esac
pkg=$(dumpsys package local.voice.r1)
path=$(echo "$pkg" | grep -m1 "codePath=/data/app/local.voice.r1-")
path=${path#*=}
port=${state#*arrayPort=}
port=${port%% *}
[ -f "$path/base.apk" ] && [ "$port" -gt 0 ] || exit 1
cd /system/usr/uni_4mic_config || exit 1
export CLASSPATH="$path/base.apk"
exec app_process /system/bin local.voice.r1.ArrayRecorder "$port" >/dev/null
'
