#!/usr/bin/env bash
# Builds the 50-second vertical launch video (1080x1920, 30 fps, light Orca style)
# from the real setup, "You're set up" and panel pages of an engine filled with demo data.
#
#   docs/launch/video/make.sh            # writes docs/launch/video/out/orcarouter-lite-50s.mp4
#
# Needs python with the repo installed (pip install -e .) plus numpy and scipy,
# node with the `playwright` package and its Chromium, ffmpeg, and the Inter,
# Inter Display and JetBrains Mono fonts. Everything runs in a throwaway HOME,
# so your real ~/.orcarouter-lite and agent settings are never touched.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
OUT="${OUT:-$HERE/out}"
PORT="${PORT:-8799}"
PY="${PYTHON:-python3}"
export NODE_PATH="${NODE_PATH:-$(npm root -g 2>/dev/null)}"

for tool in node ffmpeg "$PY"; do
  command -v "$tool" >/dev/null || { echo "make.sh: $tool is required" >&2; exit 1; }
done

mkdir -p "$HERE/assets/agents" "$OUT"
cp "$ROOT/desktop/src-tauri/app-icon.png" "$HERE/assets/"
cp "$ROOT"/desktop/ui/assets/agents/*.svg "$HERE/assets/agents/"

# 1. Screenshots of the real app pages, from a demo engine in a throwaway HOME.
WORK="$(mktemp -d "${TMPDIR:-/tmp}/orca-video-demo.XXXXXX")"
ENGINE_PID=""
cleanup() {
  [ -n "$ENGINE_PID" ] && kill "$ENGINE_PID" 2>/dev/null || true
  wait 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT
DEMO_HOME="$WORK/home"
DEMO_ORCA="$DEMO_HOME/.orcarouter-lite"
# A pretend computer with seven coding agents installed, plus Cursor (manual).
for d in .claude .codex .gemini .config/opencode .kimi-code .config/goose .cursor .openclaw; do
  mkdir -p "$DEMO_HOME/$d"
done
(cd "$ROOT" && HOME="$DEMO_HOME" ORCA_HOME="$DEMO_ORCA" exec "$PY" -c 'from app.orca_cli import entrypoint; entrypoint()' up --port "$PORT") \
  >"$WORK/engine.log" 2>&1 &
ENGINE_PID=$!
for _ in $(seq 1 60); do
  [ -s "$DEMO_ORCA/engine.json" ] && curl -sf "http://127.0.0.1:$PORT/health" >/dev/null && break
  sleep 1
done
curl -sf "http://127.0.0.1:$PORT/health" >/dev/null || { cat "$WORK/engine.log" >&2; exit 1; }
BASE="http://127.0.0.1:$PORT"
KEY="$(cat "$DEMO_ORCA/app.key")"
node "$HERE/capture.cjs" setup "$BASE" "$KEY" "$HERE/assets"
node "$HERE/capture.cjs" done "$BASE" "$KEY" "$HERE/assets"
(cd "$ROOT" && HOME="$DEMO_HOME" ORCA_HOME="$DEMO_ORCA" "$PY" desktop/scripts/seed_demo.py)  # $4.05 today, $20.00 budget
node "$HERE/capture.cjs" spend "$BASE" "$KEY" "$HERE/assets"
curl -sf -X PUT -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"daily_budget_cents": 500}' "$BASE/v1/app/settings" >/dev/null
node "$HERE/capture.cjs" alert "$BASE" "$KEY" "$HERE/assets"            # same spend, 81% of a $5.00 budget
kill "$ENGINE_PID" 2>/dev/null || true

# 2. Soundtrack (synthesised, with effects at the timeline's cue points), frames, mux.
node "$HERE/render.cjs" cues "$OUT/cues.json"
"$PY" "$HERE/music.py" "$OUT/cues.json" "$OUT/soundtrack.wav"
node "$HERE/render.cjs" video "$OUT/silent.mp4" 30 50
ffmpeg -loglevel error -y -i "$OUT/silent.mp4" -i "$OUT/soundtrack.wav" \
  -filter:a "volume=-0.3dB,afade=t=out:st=49.3:d=0.7,alimiter=limit=0.68:attack=2:release=60:level=0" \
  -map 0:v -map 1:a -c:v copy -c:a aac -b:a 192k -t 50 -movflags +faststart "$OUT/orcarouter-lite-50s.mp4"
node "$HERE/render.cjs" stills "$OUT" 6.9 && mv "$OUT/t06.90.png" "$OUT/cover.png"
echo "Wrote $OUT/orcarouter-lite-50s.mp4"
