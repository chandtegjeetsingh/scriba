#!/usr/bin/env bash
# Поднимает аудиоканал (PulseAudio null-sink) и запускает бота в виртуальном экране Xvfb.
set -e
cd "$(dirname "$0")"
URL="$1"

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/scriba-runtime}"
mkdir -p "$XDG_RUNTIME_DIR" && chmod 700 "$XDG_RUNTIME_DIR"
export BOT_BROWSER_CHANNEL="${BOT_BROWSER_CHANNEL:-chrome}"

# Телемост не пускает с части зарубежных адресов: для них задайте TELEMOST_PROXY (российский прокси).
case "$URL" in
  *telemost.yandex*|*yandex.ru*) [ -n "$TELEMOST_PROXY" ] && export BOT_PROXY="$TELEMOST_PROXY" ;;
esac

# Тихий фейковый микрофон, чтобы бот не издавал тестовый сигнал Chrome
SILENCE_WAV="$XDG_RUNTIME_DIR/silence.wav"
[ -f "$SILENCE_WAV" ] || ffmpeg -y -hide_banner -loglevel error -f lavfi -i anullsrc=r=16000:cl=mono -t 1 "$SILENCE_WAV" || true
[ -f "$SILENCE_WAV" ] && export BOT_SILENCE="$SILENCE_WAV"

# PulseAudio: звук Chrome идёт в виртуальный выход botsink, ffmpeg пишет его монитор
pulseaudio --check || pulseaudio -D --exit-idle-time=-1 --disallow-exit >/tmp/pulse.log 2>&1 || true
sleep 1
pactl list short sinks 2>/dev/null | grep -q botsink || \
  pactl load-module module-null-sink sink_name=botsink sink_properties=device.description=botsink >/dev/null
pactl set-default-sink botsink
export PULSE_SINK=botsink

exec xvfb-run -a -s "-screen 0 1280x1024x24" python serverbot.py "$URL"
