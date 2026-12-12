#!/usr/bin/env bash
# Start the kitty-conductor dashboard with a clean environment, then follow its logs.
# Strips ANTHROPIC_*/CLAUDE* vars so spawned agents never inherit a local-model
# base URL or auth from the calling shell.
#
#   ./start.sh        start (if needed) and tail the log — Ctrl+C stops tailing only
#   ./start.sh -d     start detached, print a line and exit
#
# The server runs in its own session, so it survives this script exiting or Ctrl+C.
set -euo pipefail

cd "$(dirname "$0")"

DETACH=0
[[ "${1:-}" == "-d" || "${1:-}" == "--detach" ]] && DETACH=1

URL="http://127.0.0.1:9300"
LOG=".conductor/server.log"
PIDFILE=".conductor/server.pid"
BIN=".venv/bin/kitty-conductor"

mkdir -p .conductor

# Already running?
if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    echo "Conductor already running (pid $(cat "$PIDFILE")) — $URL"
    (( DETACH )) && exit 0
    exec tail -n 50 -F "$LOG"
fi

[[ -x "$BIN" ]] || { echo "error: $BIN not found — run: .venv/bin/pip install -e '.[dev]'" >&2; exit 1; }

# Build env-stripping args: drop every ANTHROPIC_* / CLAUDE* variable.
strip_args=()
while IFS= read -r name; do
    strip_args+=("-u" "$name")
done < <(env | grep -oE '^(ANTHROPIC_[A-Za-z0-9_]+|CLAUDE[A-Za-z0-9_]*)=' | tr -d '=' || true)

tail_from=$(( $(wc -l < "$LOG") + 1 ))  # tail only this run's output, keep history

# Launch, waiting up to ~10s for the port. If the server dies right away (e.g. a
# just-stopped conductor still holds its lock while shutting down), wait it out
# and retry once instead of leaving the user with a dead pidfile.
up() { for _ in $(seq 20); do curl -sf -o /dev/null "$URL" && return 0; sleep 0.5; done; return 1; }

launch() {
    echo "---- $(date '+%F %T') starting conductor.yaml ----" >> "$LOG"
    setsid env "${strip_args[@]}" "$BIN" serve --config conductor.yaml >> "$LOG" 2>&1 &
    echo $! > "$PIDFILE"
}

launch
if ! up && ! kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    echo "Server exited during startup — retrying in case a previous instance was still shutting down..." >&2
    for _ in $(seq 15); do  # wait for the port to free up, max ~7s
        pgrep -f "kitty-conductor serve" >/dev/null || break
        sleep 0.5
    done
    launch
fi

if up; then
    echo "Conductor started (pid $(cat "$PIDFILE")) — $URL"
else
    echo "Started (pid $(cat "$PIDFILE")) but $URL not answering yet — see log below" >&2
fi

(( DETACH )) && exit 0
echo "Following $LOG (Ctrl+C to stop tailing; server keeps running, stop.sh to stop)"
exec tail -n +"$tail_from" -F "$LOG"