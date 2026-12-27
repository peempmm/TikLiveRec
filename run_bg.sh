#!/usr/bin/env bash
set -euo pipefail

# Portable background launcher — resolves project root from script location.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOGDIR="$ROOT/asset/logs"
LOGF="$LOGDIR/launcher.log"
LOCKFILE="$ROOT/asset/state/bot.lock"

mkdir -p "$LOGDIR" "$ROOT/asset/state"
exec >>"$LOGF" 2>&1
echo "=== launcher started $(date -Iseconds) (root=$ROOT) ==="

cd "$ROOT"

# Wait for ffmpeg and python3-venv if booting on a fresh VM.
for _ in $(seq 1 60); do
  if command -v ffmpeg >/dev/null 2>&1 && command -v ffprobe >/dev/null 2>&1 && python3 -c "import venv" >/dev/null 2>&1; then
    break
  fi
  sleep 2
done

if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
  echo "ERROR: ffmpeg/ffprobe missing in PATH"
  exit 1
fi

if [ ! -x .venv/bin/python ]; then
  echo "creating virtualenv..."
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
elif ! .venv/bin/python -c "import telethon, aiohttp" >/dev/null 2>&1; then
  echo "installing missing python deps..."
  .venv/bin/pip install -q -r requirements.txt
fi

# Prevent duplicate bot instances atomically with flock (no /tmp race).
exec 9>"$LOCKFILE"
if ! flock -n 9; then
  echo "bot is already running (lock held: $LOCKFILE)"
  exit 0
fi

echo "starting TikLiveRec..."
exec .venv/bin/python "$ROOT/main.py" "$@" >> "$LOGDIR/bot.run.log" 2>&1
