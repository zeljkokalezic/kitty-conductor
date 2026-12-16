"""Conductor's own state: runs, autopilot flags, WP flags and the activity feed.

Nothing here duplicates spec-kitty's lane state; lanes are always read from spec-kitty. OpenSpec has no lanes
of its own, so for OpenSpec changes the conductor keeps them here (wp_lanes, wp_history, mission_meta).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL, mission TEXT NOT NULL, wp TEXT NOT NULL,
  role TEXT NOT NULL,              -- implement | review | check (the test gate) | a phase
  kind TEXT NOT NULL DEFAULT 'primary',   -- primary | rework | nudge | adopt | chat | check | check_fix
  parent_id INTEGER,
  agent TEXT NOT NULL,
  status TEXT NOT NULL,            -- running | succeeded | failed | killed | lost
  pid INTEGER, session_id TEXT, workspace TEXT, prompt_file TEXT,
  log_path TEXT, cmd TEXT,
  exit_code INTEGER, cost_usd REAL, summary TEXT, error TEXT,
  outcome TEXT,                    -- JSON parsed from the agent's final tag
  meta TEXT,                       -- JSON: branch, base ref, review_ref, cycle
  started_at REAL NOT NULL, ended_at REAL
);
CREATE INDEX IF NOT EXISTS runs_wp ON runs(project, mission, wp);
CREATE TABLE IF NOT EXISTS autopilot (
  project TEXT NOT NULL, mission TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'idle',  -- idle | running | ready_for_accept
  PRIMARY KEY (project, mission)
);
CREATE TABLE IF NOT EXISTS wp_flags (
  project TEXT NOT NULL, mission TEXT NOT NULL, wp TEXT NOT NULL,
  flag TEXT NOT NULL, reason TEXT, at REAL NOT NULL,
  PRIMARY KEY (project, mission, wp)
);
CREATE TABLE IF NOT EXISTS wp_allowance (
  project TEXT NOT NULL, mission TEXT NOT NULL, wp TEXT NOT NULL,
  forgiven INTEGER NOT NULL,       -- rejections forgiven by an Unblock
  PRIMARY KEY (project, mission, wp)
);
CREATE TABLE IF NOT EXISTS messages (       -- what you typed to an agent from the dashboard
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL, mission TEXT NOT NULL, wp TEXT NOT NULL,
  text TEXT NOT NULL,
  files TEXT,                              -- JSON: [{name, path, rel, size, type}] uploaded with the message
  status TEXT NOT NULL DEFAULT 'pending',   -- pending | sent | failed
  run_id INTEGER, error TEXT,
  created_at REAL NOT NULL, sent_at REAL
);
CREATE TABLE IF NOT EXISTS services (       -- long-running processes (dev servers) started for an agent
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL, mission TEXT NOT NULL, wp TEXT NOT NULL,
  run_id INTEGER, name TEXT NOT NULL, cmd TEXT NOT NULL, cwd TEXT NOT NULL,
  pid INTEGER, log_path TEXT, url TEXT,
  status TEXT NOT NULL DEFAULT 'running',   -- running | stopped | exited
  started_at REAL NOT NULL, ended_at REAL
);
CREATE TABLE IF NOT EXISTS drafts (         -- a mission being specified, before spec-kitty gives it a slug
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL, brief TEXT NOT NULL, agent TEXT NOT NULL,
  known TEXT NOT NULL,                      -- JSON list of mission slugs that existed before
  mission TEXT,                             -- the real slug once adopted
  created_at REAL NOT NULL, adopted_at REAL,
  framework TEXT                            -- spec-kitty | openspec (NULL: the project's primary)
);
CREATE TABLE IF NOT EXISTS approvals (      -- gates the human approved on the dashboard
  project TEXT NOT NULL, mission TEXT NOT NULL, gate TEXT NOT NULL,   -- after:specify | before:merge ...
  approved_at REAL NOT NULL, note TEXT,
  PRIMARY KEY (project, mission, gate)
);
CREATE TABLE IF NOT EXISTS wp_lanes (        -- OpenSpec work packages: the conductor owns their lanes
  project TEXT NOT NULL, mission TEXT NOT NULL, wp TEXT NOT NULL,
  lane TEXT NOT NULL, cycles INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL,
  PRIMARY KEY (project, mission, wp)
);
CREATE TABLE IF NOT EXISTS wp_history (      -- OpenSpec work packages' Activity Log
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL, mission TEXT NOT NULL, wp TEXT NOT NULL,
  at REAL NOT NULL, actor TEXT NOT NULL, note TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mission_meta (    -- per-mission facts a backend records (base branch, WP split, ...)
  project TEXT NOT NULL, mission TEXT NOT NULL, key TEXT NOT NULL, value TEXT,
  PRIMARY KEY (project, mission, key)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at REAL NOT NULL, level TEXT NOT NULL,
  project TEXT, mission TEXT, wp TEXT, message TEXT NOT NULL
);
"""

ACTIVE = "running"
CHECK = "check"   # role (and kind) of a test-gate run: the project's check command, not an agent session


@dataclass
class Run:
    id: int
    project: str
    mission: str
    wp: str
    role: str
    kind: str
    parent_id: int | None
    agent: str
    status: str
    pid: int | None
    session_id: str | None
    workspace: str | None
    prompt_file: str | None
    log_path: str | None
    cmd: str | None
    exit_code: int | None
    cost_usd: float | None
    summary: str | None
    error: str | None
    outcome: str | None
    meta: str | None
    started_at: float
    ended_at: float | None

    @property
    def active(self) -> bool:
        return self.status == ACTIVE

    @property
    def is_check(self) -> bool:
        return self.role == CHECK

    @property
    def hit_limit(self) -> bool:
        """The Claude plan's usage limit cut this run off (not a human stop)."""
        return self.status != "killed" and self.error == "usage_limit_reached"

    @property
    def duration(self) -> float:
        return (self.ended_at or time.time()) - self.started_at

    @property
    def result(self) -> dict:
        return json.loads(self.outcome) if self.outcome else {}

    @property
    def info(self) -> dict:
        return json.loads(self.meta) if self.meta else {}

    @property
    def argv(self) -> list[str]:
        return json.loads(self.cmd) if self.cmd else []


class State:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)
            # Databases written before messages carried uploads: add the column in place.
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(messages)")}
            if "files" not in cols:
                self._db.execute("ALTER TABLE messages ADD COLUMN files TEXT")
            # ... and before a project could run both frameworks (a draft records the one it was started for).
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(drafts)")}
            if "framework" not in cols:
                self._db.execute("ALTER TABLE drafts ADD COLUMN framework TEXT")

    def _q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _x(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            return self._db.execute(sql, args).lastrowid

    # ---- runs --------------------------------------------------------------
    def add_run(self, **f) -> int:
        f.setdefault("started_at", time.time())
        f.setdefault("status", ACTIVE)
        for k in ("cmd", "meta", "outcome"):
            if k in f and f[k] is not None and not isinstance(f[k], str):
                f[k] = json.dumps(f[k])
        cols = ", ".join(f)
        return self._x(f"INSERT INTO runs ({cols}) VALUES ({', '.join('?' * len(f))})", tuple(f.values()))

    def update_run(self, run_id: int, **f) -> None:
        for k in ("cmd", "meta", "outcome"):
            if k in f and f[k] is not None and not isinstance(f[k], str):
                f[k] = json.dumps(f[k])
        sets = ", ".join(f"{k} = ?" for k in f)
        self._x(f"UPDATE runs SET {sets} WHERE id = ?", (*f.values(), run_id))

    def run(self, run_id: int) -> Run | None:
        rows = self._q("SELECT * FROM runs WHERE id = ?", (run_id,))
        return Run(**dict(rows[0])) if rows else None

    def runs(self, *, project: str | None = None, mission: str | None = None, wp: str | None = None,
             active: bool | None = None, limit: int = 200) -> list[Run]:
        where, args = [], []
        for col, val in (("project", project), ("mission", mission), ("wp", wp)):
            if val is not None:
                where.append(f"{col} = ?")
                args.append(val)
        if active is not None:
            where.append("status = ?" if active else "status != ?")
            args.append(ACTIVE)
        sql = "SELECT * FROM runs" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY id DESC LIMIT ?"
        return [Run(**dict(r)) for r in self._q(sql, (*args, limit))]

    def latest_run(self, project: str, mission: str, wp: str) -> Run | None:
        r = self.runs(project=project, mission=mission, wp=wp, limit=1)
        return r[0] if r else None

    def current_run(self, project: str, mission: str, wp: str) -> Run | None:
        """The run that decides what happens next: an active run if there is one, else the newest."""
        active = self.runs(project=project, mission=mission, wp=wp, active=True, limit=1)
        return active[0] if active else self.latest_run(project, mission, wp)

    def nudges_since_primary(self, project: str, mission: str, wp: str) -> int:
        n = 0
        for r in self.runs(project=project, mission=mission, wp=wp, limit=50):
            if r.kind != "nudge":
                break
            n += 1
        return n

    # ---- autopilot ---------------------------------------------------------
    def autopilot(self, project: str, mission: str) -> tuple[bool, str]:
        rows = self._q("SELECT enabled, state FROM autopilot WHERE project=? AND mission=?", (project, mission))
        return (bool(rows[0]["enabled"]), rows[0]["state"]) if rows else (False, "idle")

    def set_autopilot(self, project: str, mission: str, enabled: bool, state: str | None = None) -> None:
        st = state or ("running" if enabled else "idle")
        self._x(
            "INSERT INTO autopilot (project, mission, enabled, state) VALUES (?,?,?,?) "
            "ON CONFLICT(project, mission) DO UPDATE SET enabled=excluded.enabled, state=excluded.state",
            (project, mission, int(enabled), st),
        )

    # ---- flags -------------------------------------------------------------
    def flags(self, project: str, mission: str) -> dict[str, dict]:
        rows = self._q("SELECT wp, flag, reason, at FROM wp_flags WHERE project=? AND mission=?", (project, mission))
        return {r["wp"]: dict(r) for r in rows}

    def set_flag(self, project: str, mission: str, wp: str, flag: str, reason: str) -> None:
        self._x("INSERT OR REPLACE INTO wp_flags VALUES (?,?,?,?,?,?)",
                (project, mission, wp, flag, reason, time.time()))

    def clear_flag(self, project: str, mission: str, wp: str) -> None:
        self._x("DELETE FROM wp_flags WHERE project=? AND mission=? AND wp=?", (project, mission, wp))

    def forgiven(self, project: str, mission: str) -> dict[str, int]:
        rows = self._q("SELECT wp, forgiven FROM wp_allowance WHERE project=? AND mission=?", (project, mission))
        return {r["wp"]: r["forgiven"] for r in rows}

    def forgive(self, project: str, mission: str, wp: str, count: int) -> None:
        self._x("INSERT OR REPLACE INTO wp_allowance VALUES (?,?,?,?)", (project, mission, wp, count))

    # ---- activity feed -----------------------------------------------------
    # ---- drafts and gates -----------------------------------------------------
    def add_draft(self, project: str, brief: str, agent: str, known: list[str], framework: str | None = None) -> int:
        return self._x("INSERT INTO drafts (project, brief, agent, known, created_at, framework) VALUES (?,?,?,?,?,?)",
                       (project, brief, agent, json.dumps(known), time.time(), framework))

    def draft(self, draft_id: int) -> dict | None:
        rows = self._q("SELECT id, project, mission, framework FROM drafts WHERE id = ?", (draft_id,))
        return dict(rows[0]) if rows else None

    def drafts(self, *, pending: bool | None = None, project: str | None = None) -> list[dict]:
        where, args = [], []
        if pending is not None:
            where.append("mission IS NULL" if pending else "mission IS NOT NULL")
        if project is not None:
            where.append("project = ?")
            args.append(project)
        sql = "SELECT * FROM drafts" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC"
        out = []
        for r in self._q(sql, tuple(args)):
            d = dict(r)
            d["known"] = json.loads(d["known"])
            d["key"] = f"draft-{d['id']}"
            out.append(d)
        return out

    def adopt_draft(self, draft_id: int, project: str, slug: str, rename_from: str | None = None) -> None:
        self.rename_mission(project, rename_from or f"draft-{draft_id}", slug)
        self._x("UPDATE drafts SET mission = ?, adopted_at = ? WHERE id = ?", (slug, time.time(), draft_id))

    def rename_mission(self, project: str, old: str, new: str) -> None:
        """Everything the conductor recorded under a draft key moves to the mission's real slug."""
        for table in ("runs", "messages", "services", "wp_flags", "events", "approvals", "autopilot",
                      "wp_lanes", "wp_history", "mission_meta"):
            self._x(f"UPDATE OR REPLACE {table} SET mission = ? WHERE project = ? AND mission = ?", (new, project, old))

    def approvals(self, project: str, mission: str) -> set[str]:
        return {r["gate"] for r in self._q("SELECT gate FROM approvals WHERE project = ? AND mission = ?",
                                           (project, mission))}

    def approve(self, project: str, mission: str, gate: str, note: str | None = None) -> None:
        self._x("INSERT OR REPLACE INTO approvals (project, mission, gate, approved_at, note) VALUES (?,?,?,?,?)",
                (project, mission, gate, time.time(), note))

    # ---- OpenSpec lanes, history and mission facts -----------------------------
    def wp_lanes(self, project: str, mission: str) -> dict[str, dict]:
        rows = self._q("SELECT wp, lane, cycles, updated_at FROM wp_lanes WHERE project=? AND mission=?",
                       (project, mission))
        return {r["wp"]: dict(r) for r in rows}

    def set_wp_lane(self, project: str, mission: str, wp: str, lane: str, cycles: int | None = None) -> None:
        """Move a WP; `cycles` (review rejections) is kept unless given."""
        self._x("INSERT INTO wp_lanes (project, mission, wp, lane, cycles, updated_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(project, mission, wp) DO UPDATE SET lane=excluded.lane, updated_at=excluded.updated_at"
                + (", cycles=excluded.cycles" if cycles is not None else ""),
                (project, mission, wp, lane, cycles or 0, time.time()))

    def wp_lanes_mtime(self, project: str, mission: str) -> float:
        rows = self._q("SELECT MAX(updated_at) AS t FROM wp_lanes WHERE project=? AND mission=?", (project, mission))
        return float(rows[0]["t"] or 0.0) if rows else 0.0

    def add_wp_history(self, project: str, mission: str, wp: str, actor: str, note: str) -> None:
        self._x("INSERT INTO wp_history (project, mission, wp, at, actor, note) VALUES (?,?,?,?,?,?)",
                (project, mission, wp, time.time(), actor, note))

    def wp_history(self, project: str, mission: str, wp: str) -> list[dict]:
        return [dict(r) for r in self._q("SELECT at, actor, note FROM wp_history WHERE project=? AND mission=? "
                                         "AND wp=? ORDER BY id", (project, mission, wp))]

    def mission_meta(self, project: str, mission: str) -> dict[str, str]:
        return {r["key"]: r["value"] for r in self._q("SELECT key, value FROM mission_meta WHERE project=? AND "
                                                      "mission=?", (project, mission))}

    def set_mission_meta(self, project: str, mission: str, key: str, value: str | None) -> None:
        self._x("INSERT OR REPLACE INTO mission_meta (project, mission, key, value) VALUES (?,?,?,?)",
                (project, mission, key, value))

    # ---- messages to agents -------------------------------------------------
    def add_message(self, project: str, mission: str, wp: str, text: str,
                    files: list[dict] | None = None) -> int:
        return self._x("INSERT INTO messages (project, mission, wp, text, files, created_at) "
                       "VALUES (?,?,?,?,?,?)",
                       (project, mission, wp, text, json.dumps(files) if files else None, time.time()))

    def messages(self, *, project: str | None = None, mission: str | None = None, wp: str | None = None,
                 status: str | None = None, limit: int = 50) -> list[dict]:
        where, args = [], []
        for col, val in (("project", project), ("mission", mission), ("wp", wp), ("status", status)):
            if val is not None:
                where.append(f"{col} = ?")
                args.append(val)
        sql = "SELECT * FROM messages" + (" WHERE " + " AND ".join(where) if where else "")
        out = []
        for r in self._q(sql + " ORDER BY id DESC LIMIT ?", (*args, limit)):
            row = dict(r)
            row["files"] = json.loads(row["files"]) if row.get("files") else []
            out.append(row)
        return out

    def update_message(self, msg_id: int, **f) -> None:
        sets = ", ".join(f"{k} = ?" for k in f)
        self._x(f"UPDATE messages SET {sets} WHERE id = ?", (*f.values(), msg_id))

    # ---- services ------------------------------------------------------------
    def add_service(self, **f) -> int:
        f.setdefault("started_at", time.time())
        cols = ", ".join(f)
        return self._x(f"INSERT INTO services ({cols}) VALUES ({', '.join('?' * len(f))})", tuple(f.values()))

    def services(self, *, project: str | None = None, mission: str | None = None, wp: str | None = None,
                 running: bool | None = None, limit: int = 50) -> list[dict]:
        where, args = [], []
        for col, val in (("project", project), ("mission", mission), ("wp", wp)):
            if val is not None:
                where.append(f"{col} = ?")
                args.append(val)
        if running is not None:
            where.append("status = 'running'" if running else "status != 'running'")
        sql = "SELECT * FROM services" + (" WHERE " + " AND ".join(where) if where else "")
        return [dict(r) for r in self._q(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))]

    def service(self, sid: int) -> dict | None:
        rows = self._q("SELECT * FROM services WHERE id = ?", (sid,))
        return dict(rows[0]) if rows else None

    def update_service(self, sid: int, **f) -> None:
        sets = ", ".join(f"{k} = ?" for k in f)
        self._x(f"UPDATE services SET {sets} WHERE id = ?", (*f.values(), sid))

    def log(self, message: str, *, level: str = "info", project: str | None = None,
            mission: str | None = None, wp: str | None = None) -> None:
        self._x("INSERT INTO events (at, level, project, mission, wp, message) VALUES (?,?,?,?,?,?)",
                (time.time(), level, project, mission, wp, message))

    def events(self, limit: int = 50, project: str | None = None, mission: str | None = None) -> list[dict]:
        if mission:
            rows = self._q("SELECT * FROM events WHERE project=? AND mission=? ORDER BY id DESC LIMIT ?",
                           (project, mission, limit))
        else:
            rows = self._q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]
