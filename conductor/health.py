"""Agent health: is the binary installed, and (for a local-model wrapper) is a model loaded?"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import httpx

from .config import AgentCfg

STRATA_URL = "http://127.0.0.1:47831/api/native"
MAYA_URL = "http://127.0.0.1:8080/v1/models"
# Health kinds that probe a local model server instead of Claude's plan: no usage limits, no real cost.
LOCAL_MODELS = {"strata", "maya"}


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
    if cfg.health == "maya":
        try:
            data = httpx.get(MAYA_URL, timeout=2).json()
        except Exception:
            return Health(False, "Project Maya server not running")
        loaded = [m for m in data.get("data") or [] if (m.get("status") or {}).get("value") == "loaded"]
        if not loaded:
            return Health(False, "no model loaded in Project Maya")
        return Health(True, f"Project Maya: {loaded[0].get('id', 'model ready')}")
    return Health(True, "ready")


def interpreter(binary: str) -> str | None:
    """The Python that runs a console script (pipx / uv tool / venv): its shebang, else a sibling python."""
    path = shutil.which(binary)
    if not path:
        return None
    real = Path(path).resolve()
    try:
        first = real.read_bytes()[:400].split(b"\n", 1)[0].decode()
    except OSError:
        first = ""
    if first.startswith("#!") and "python" in first and " " not in first[2:].strip():
        return first[2:].strip()
    sib = real.parent / "python"
    return str(sib) if sib.exists() else None


def check_spec_kitty(binary: str) -> Health:
    """spec-kitty is installed, and its own interpreter has pytest: `spec-kitty review` (the mission review
    phase) refuses to run without it (MISSION_REVIEW_TEST_EXTRA_MISSING)."""
    if not shutil.which(binary):
        return Health(False, f"{binary} not found on PATH")
    py = interpreter(binary)
    if not py:
        return Health(True, "ready (could not find its Python to check for pytest)")
    try:
        r = subprocess.run([py, "-c", "import pytest"], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return Health(True, f"ready (pytest check failed: {e})")
    if r.returncode != 0:
        fix = "pipx inject spec-kitty-cli pytest" if "/pipx/" in py else f"{py} -m pip install pytest"
        return Health(False, f"pytest missing from spec-kitty's Python, so `spec-kitty review` can't run: {fix}")
    return Health(True, "ready")


def check_openspec(binary: str) -> Health:
    """The OpenSpec CLI is installed and answers `--version` (the conductor reads its JSON output)."""
    if not shutil.which(binary):
        return Health(False, f"{binary} not found on PATH (npm install -g @fission-ai/openspec)")
    try:
        r = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return Health(False, f"{binary} --version failed: {e}")
    if r.returncode != 0:
        return Health(False, f"{binary} --version failed: {(r.stderr or r.stdout).strip()[:200]}")
    return Health(True, f"ready ({r.stdout.strip() or 'version unknown'})")
