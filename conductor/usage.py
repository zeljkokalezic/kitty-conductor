"""Plan usage limits (Claude Code & Antigravity CLI).

Two sources, newest wins:
- CLI usage polls (`claude -p /usage` or `agy usage --json`), run every `limits.usage_poll_seconds`.
- Stream-json log events (`rate_limit_event` for Claude; quota-exhausted `result` errors for Antigravity).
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

LABELS = {"five_hour": "5h", "seven_day": "7d", "seven_day_opus": "7d opus", "seven_day_sonnet": "7d sonnet",
          "weekly": "7d", "gemini-weekly": "7d"}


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
    source: str = ""              # "usage command" | "agy usage" | "agy api key" | "run #N"
    error: str | None = None      # last poll failure, shown on the pill

    @property
    def limited(self) -> bool:
        """Out of quota right now (and the reset time hasn't passed yet)."""
        return self.limited_at(time.time())

    def limited_at(self, now: float) -> bool:
        """Out of quota at `now`: rejected, and the reset time is still ahead."""
        if self.status != "rejected":
            return False
        return not self.resets_at or self.resets_at > now

    @property
    def hide_pill(self) -> bool:
        """Nothing to show while the agent is simply out of quota: either the reading rejects it (with the
        reset still in the future), or every current window sits at 100%.

        A window counts only while it is current (not reset since the reading)."""
        if self.limited:
            return True
        return bool(self.windows) and all(not w.expired and w.utilization >= 1.0 for w in self.windows)


_AGY_QUOTA_ERR = re.compile(r"RESOURCE_EXHAUSTED|\b429\b|too many requests|quota.*(?:exceeded|exhausted|limit)|"
                            r"(?:rate|usage)\s+limit", re.I)


def parse_event(ev: dict) -> Usage | None:
    if ev.get("event") == "result":
        r = ev.get("result") or {}
        err = r.get("error") or ""
        if r.get("status") != "SUCCESS" and err and _AGY_QUOTA_ERR.search(err):
            return Usage([], "rejected", None)
        return None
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
    """The newest rate/quota limit event in one stream-json log."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - tail_bytes))
            text = fh.read().decode("utf-8", "replace")
        mtime = path.stat().st_mtime
    except OSError:
        return None
    for line in reversed(text.splitlines()):
        if '"rate_limit_event"' not in line and '"event":"result"' not in line and '"event": "result"' not in line:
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


def _parse_iso(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_agy_usage(payload: dict, now: float | None = None, model: str | None = None) -> Usage | None:
    """Parse `agy usage --json` output into a Usage snapshot."""
    if not isinstance(payload, dict):
        return None
    data = (payload.get("command") or {}).get("data") or {}
    groups = data.get("groups") or []
    if not groups:
        return None
    selected = groups
    if model and len(groups) > 1:
        needle = model.replace("-", " ").lower()
        # Try matching group description/name against model slug words (e.g. "gemini 4 hydrogen")
        tokens = [t for t in needle.split() if t not in ("low", "medium", "high", "xhigh", "max")]
        matched = [g for g in groups if any(
            " ".join(tokens[:k]) in f"{g.get('name', '')} {g.get('description', '')}".lower()
            for k in (len(tokens), max(1, len(tokens) - 1)) if tokens
        )]
        if matched:
            selected = matched

    wins: list[Window] = []
    multi = len(selected) > 1
    for g in selected:
        gname = str(g.get("name") or "").split()[0]
        for b in g.get("buckets") or []:
            rem = b.get("remaining_fraction")
            if rem is None:
                continue
            rem_f = float(rem)
            util = max(0.0, min(1.0, 1.0 - rem_f))
            w_raw = str(b.get("window") or b.get("id") or "weekly").lower()
            short = "5h" if ("5h" in w_raw or "five" in w_raw or "session" in w_raw) else "7d"
            label = f"{gname} {short}".strip() if multi else short
            status = "rejected" if rem_f <= 0 else ("allowed_warning" if util >= 0.8 else "allowed")
            wins.append(Window(label, util, _parse_iso(b.get("reset_time")), status))
    if not wins:
        return None
    blocked = [w for w in wins if w.status == "rejected"]
    return Usage(wins, "rejected" if blocked else "allowed",
                 max((w.resets_at or 0) for w in blocked) or None if blocked else None,
                 at=now or time.time(), source="agy usage")


def poll_agy(binary: str, cwd: Path, timeout: int = 60, model: str | None = None) -> Usage:
    """Run Antigravity CLI's `agy usage --json` command headless."""
    try:
        proc = subprocess.run([binary, "usage", "--json"], cwd=cwd, capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
        payload = json.loads(proc.stdout or "{}")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        return Usage(error=f"usage check failed: {e}"[:200], at=time.time())
    u = parse_agy_usage(payload, model=model)
    if u:
        return u
    err = str(payload.get("error") or payload.get("response") or "").strip()
    if "api key" in err.lower():
        return Usage(at=time.time(), source="agy api key")
    return Usage(error=f"usage check: unrecognised output: {(err or proc.stdout)[:120]!r}", at=time.time())


def poll(binary: str, cwd: Path, timeout: int = 60, kind: str = "claude", model: str | None = None) -> Usage:
    """Poll plan usage for a Claude or Antigravity binary."""
    if kind == "agy":
        return poll_agy(binary, cwd, timeout=timeout, model=model)
    try:
        proc = subprocess.run([binary, "-p", "--output-format", "json", "--no-session-persistence"],
                              input="/usage", cwd=cwd, capture_output=True, text=True, timeout=timeout)
        text = json.loads(proc.stdout or "{}").get("result") or ""
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        return Usage(error=f"usage check failed: {e}"[:200], at=time.time())
    return parse_usage_text(text) or Usage(error=f"usage check: unrecognised output: {text[:120]!r}",
                                           at=time.time())
