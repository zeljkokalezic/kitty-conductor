"""Agent health: is the binary installed, and (for claude-strata) is a local model loaded?"""

from __future__ import annotations

import shutil
from dataclasses import dataclass

import httpx

from .config import AgentCfg

STRATA_URL = "http://127.0.0.1:47831/api/native"


@dataclass
class Health:
    ok: bool
    detail: str


def check(cfg: AgentCfg) -> Health:
    if not shutil.which(cfg.binary):
        return Health(False, f"{cfg.binary} not found on PATH")
    if cfg.health == "strata":
        try:
            data = httpx.get(STRATA_URL, timeout=2).json()
        except Exception:
            return Health(False, "Strata app not running")
        ready = [i for i in data.get("instances") or [] if i.get("status") == "ready"]
        if not ready:
            return Health(False, "no model loaded in Strata")
        return Health(True, f"Strata: {ready[0].get('apiModelId', 'model ready')}")
    return Health(True, "ready")
