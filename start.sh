#!/usr/bin/env bash
# Start the kitty-conductor dashboard in the background with a clean environment.
# Strips ANTHROPIC_*/CLAUDE* vars so spawned agents never inherit a local-model
# base URL or auth from the calling shell.
set -euo pipefail

cd "$(dirname "$0")"

URL="http://127.0.0.1:9300"
LOG=".conductor/server.log"
PIDFILE=".conductor/server.pid"
BIN=".venv/bin/kitty-conductor"

mkdir -p .conductor

# Already running?
if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    echo "Conductor already running (pid $(cat "$PIDFILE")) — $URL"
    exit 0
fi

[[ -x "$BIN" ]] || { echo "error: $BIN not found — run: .venv/bin/pip install -e '.[dev]'" >&2; exit 1; }

# Build env-stripping args: drop every ANTHROPIC_* / CLAUDE* variable.
strip_args=()
while IFS= read -r name; do
    strip_args+=("-u" "$name")
done < <(env | grep -oE '^(ANTHROPIC_[A-Za-z0-9_]+|CLAUDE[A-Za-z0-9_]*)=' | tr -d '=' || true)

setsid env "${strip_args[@]}" "$BIN" serve --config conductor.yaml >> "$LOG" 2>&1 &
echo $! > "$PIDFILE"

# Wait for the port to answer (up to ~10s), then report.
for _ in $(seq 20); do
    curl -sf -o /dev/null "$URL" && break
    sleep 0.5
done

if curl -sf -o /dev/null "$URL"; then
    echo "Conductor started (pid $(cat "$PIDFILE")) — $URL"
else
    echo "Started (pid $(cat "$PIDFILE")) but $URL not answering yet — check $LOG" >&2
fi