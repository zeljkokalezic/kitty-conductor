#!/usr/bin/env bash
# Restart the conductor: stop it, wait for the old process to actually exit (it keeps its lock
# while shutting down), then start a fresh one detached (start.sh strips ANTHROPIC_*/CLAUDE* vars).
set -euo pipefail

cd "$(dirname "$0")"
PIDFILE=".conductor/server.pid"

old_pid=""
[[ -f "$PIDFILE" ]] && old_pid=$(cat "$PIDFILE")

./stop.sh

if [[ -n "$old_pid" ]]; then  # give it up to ~10s to finish shutting down and release the lock
    for _ in $(seq 20); do
        kill -0 "$old_pid" 2>/dev/null || break
        sleep 0.5
    done
    if kill -0 "$old_pid" 2>/dev/null; then
        echo "pid $old_pid is still shutting down — starting anyway; start.sh retries if the lock is held" >&2
    fi
fi

exec ./start.sh -d