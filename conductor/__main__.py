"""kitty-conductor serve --config conductor.yaml"""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import sys
from pathlib import Path

import uvicorn

from . import config as config_mod


def main() -> None:
    ap = argparse.ArgumentParser(prog="kitty-conductor")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the dashboard and the autopilot loop")
    s.add_argument("--config", default="conductor.yaml", type=Path)
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # Strata health probe runs every tick
    cfg_path = args.config.resolve()
    cfg = config_mod.load(cfg_path)  # fail fast on a bad config

    # One conductor per data dir: two schedulers would double-dispatch the same WPs.
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    lock = (cfg.data_dir / "conductor.lock").open("a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.seek(0)
        sys.exit(f"Another Kitty Conductor (pid {lock.read().strip() or '?'}) is using {cfg.data_dir}. Stop it first.")
    lock.seek(0)
    lock.truncate()
    lock.write(str(os.getpid()))
    lock.flush()

    from .web.app import create_app
    # Browsers hold SSE streams open forever; without a timeout a SIGTERM'd server never finishes
    # shutting down and its autopilot loop keeps running.
    uvicorn.run(create_app(cfg_path), host=args.host or cfg.host, port=args.port or cfg.port,
                log_level="warning", timeout_graceful_shutdown=3)


if __name__ == "__main__":
    main()
