"""Claude plan usage limits.

Two sources, newest wins:
- `claude -p /usage`: Claude Code's own usage command, run headless. It makes no model call and costs
  nothing; the conductor polls it every `limits.usage_poll_seconds` so the reading is always current.
- `rate_limit_event` lines in each Claude run's stream-json output, which arrive during runs.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field
from pathlib import Path

LABELS = {"five_hour": "5h", "seven_day": "7d", "seven_day_opus": "7d opus", "seven_day_sonnet": "7d sonnet"}


@dataclass
class Window:
    name: str
    utilization: float            # 0..1
    resets_at: float | None
    status: str                   # allowed | allowed_warning | rejected

    @property
    def label(self) -> str:
        return LABELS.get(self.name, self.name)

    @property
    def expired(self) -> bool:
        """The window has reset since this reading: its utilization is no longer known."""
        return bool(self.resets_at) and self.resets_at <= time.time()

    @property
    def pct(self) -> int:
        return round(self.utilization * 100)

    @property
    def level(self) -> str:
        if self.expired:
            return "stale"
        if self.status == "rejected" or self.utilization >= 0.95:
            return "bad"
        return "warn" if self.status == "allowed_warning" or self.utilization >= 0.8 else "ok"


@dataclass
class Usage:
    windows: list[Window] = field(default_factory=list)
    status: str = "allowed"
    resets_at: float | None = None
    at: float = 0.0               # when the reading was taken
    run_id: int | None = None     # the run whose output carried it, if any
    source: str = ""              # "usage command" | "run #N"
    error: str | None = None      # last poll failure, shown on the pill

    @property
    def limited(self) -> bool:
        """Out of quota right now (and the reset time hasn't passed yet)."""
        if self.status != "rejected":
            return False
        return not self.resets_at or self.resets_at > time.time()


def parse_event(ev: dict) -> Usage | None:
    info = ev.get("rate_limit_info") if ev.get("type") == "rate_limit_event" else None
    if not isinstance(info, dict):
        return None
    wins = []
    for name, w in (info.get("unifiedWindows") or {}).items():
        if isinstance(w, dict) and w.get("utilization") is not None:
            wins.append(Window(name, float(w["utilization"]), w.get("resetsAt"), w.get("status") or "allowed"))
    order = list(LABELS)
    wins.sort(key=lambda w: order.index(w.name) if w.name in order else len(order))
    return Usage(wins, info.get("status") or "allowed", info.get("resetsAt"))


def from_log(path: Path, tail_bytes: int = 2_000_000) -> Usage | None:
    """The newest rate_limit_event in one stream-json log."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - tail_bytes))
            text = fh.read().decode("utf-8", "replace")
        mtime = path.stat().st_mtime
    except OSError:
        return None
    for line in reversed(text.splitlines()):
        if '"rate_limit_event"' not in line:
            continue
        try:
            u = parse_event(json.loads(line))
        except json.JSONDecodeError:
            continue
        if u:
            u.at = mtime
            return u
    return None


_cache: dict[tuple[str, float], Usage | None] = {}


def latest(logs: list[tuple[int, Path]]) -> Usage | None:
    """Newest reading across (run_id, log path) pairs, newest log first."""
    best: Usage | None = None
    for run_id, path in logs:
        try:
            key = (str(path), path.stat().st_mtime)
        except OSError:
            continue
        if key not in _cache:
            _cache[key] = from_log(path)
        u = _cache[key]
        if u and (best is None or u.at > best.at):
            best = Usage(u.windows, u.status, u.resets_at, u.at, run_id, f"run #{run_id}")
    if len(_cache) > 500:
        _cache.clear()
    return best


# ---- `claude -p /usage` -----------------------------------------------------------------------
# Newer Claude Code inserts extra segments between "used" and "resets" ("· 1h 23m of 5h", "· day 7 of 7"),
# so anything on the line between them is skipped.
_USAGE_LINE = re.compile(r"^Current (session|week)(?: \(([^)]*)\))?:\s*(\d+(?:\.\d+)?)% used(?:[^\n]*?resets\s+(.+?))?\s*$",
                         re.M)
_RESET = re.compile(r"^(?:(?P<mon>[A-Z][a-z]{2}) (?P<day>\d{1,2}),?\s+)?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)"
                    r"(?:\s*\((?P<tz>[^)]+)\))?", re.I)
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def parse_reset(text: str, now: float | None = None) -> float | None:
    """'Dec 6, 4:40pm (Europe/Belgrade)' or '6am (Europe/Belgrade)' -> epoch seconds (next occurrence)."""
    m = _RESET.match(text.strip())
    if not m:
        return None
    try:
        tz = ZoneInfo(m["tz"]) if m["tz"] else None
    except Exception:
        tz = None
    now_dt = datetime.fromtimestamp(now or time.time(), tz)
    hour = int(m["h"]) % 12 + (12 if m["ap"].lower() == "pm" else 0)
    month = _MONTHS.index(m["mon"].title()) + 1 if m["mon"] and m["mon"].title() in _MONTHS else now_dt.month
    day = int(m["day"]) if m["day"] else now_dt.day
    dt = now_dt.replace(month=month, day=day, hour=hour, minute=int(m["m"] or 0), second=0, microsecond=0)
    if dt.timestamp() < now_dt.timestamp() - 86400:  # 'Jan 2' seen in late December
        dt = dt.replace(year=dt.year + 1)
    elif not m["mon"] and dt.timestamp() <= now_dt.timestamp():  # time only: the next one
        dt = dt + timedelta(days=1)  # wall-clock arithmetic: same time tomorrow, even across a DST change
    return dt.timestamp()


def parse_usage_text(text: str, now: float | None = None) -> Usage | None:
    wins = []
    for m in _USAGE_LINE.finditer(text or ""):
        kind, scope, pct, reset = m.groups()
        if kind == "session":
            name = "five_hour"
        else:
            sc = (scope or "all models").lower()
            name = "seven_day" if "all" in sc else f"seven_day_{sc.split()[0]}"
        u = float(pct) / 100
        wins.append(Window(name, u, parse_reset(reset, now) if reset else None,
                           "rejected" if u >= 1 else "allowed"))
    if not wins:
        return None
    order = list(LABELS)
    wins.sort(key=lambda w: order.index(w.name) if w.name in order else len(order))
    blocked = [w for w in wins if w.status == "rejected"]
    return Usage(wins, "rejected" if blocked else "allowed",
                 max((w.resets_at or 0) for w in blocked) or None if blocked else None,
                 at=now or time.time(), source="usage command")


def poll(binary: str, cwd: Path, timeout: int = 60) -> Usage:
    """Run Claude Code's own /usage command headless (no model call, no cost, no saved session)."""
    try:
        proc = subprocess.run([binary, "-p", "--output-format", "json", "--no-session-persistence"],
                              input="/usage", cwd=cwd, capture_output=True, text=True, timeout=timeout)
        text = json.loads(proc.stdout or "{}").get("result") or ""
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        return Usage(error=f"usage check failed: {e}"[:200], at=time.time())
    return parse_usage_text(text) or Usage(error=f"usage check: unrecognised output: {text[:120]!r}",
                                           at=time.time())
