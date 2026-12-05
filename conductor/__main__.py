"""kitty-conductor serve --config conductor.yaml"""

from __future__ import annotations

import argparse
import logging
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
    from .web.app import create_app
    uvicorn.run(create_app(cfg_path), host=args.host or cfg.host, port=args.port or cfg.port, log_level="warning")


if __name__ == "__main__":
    main()
