#!/usr/bin/env bash
# Stop the conductor started by start.sh.
set -euo pipefail

cd "$(dirname "$0")"
PIDFILE=".conductor/server.pid"

if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    kill "$(cat "$PIDFILE")"
    rm -f "$PIDFILE"
    echo "Conductor stopped."
else
    echo "Conductor is not running (no live pid in $PIDFILE)."
    rm -f "$PIDFILE"
fi