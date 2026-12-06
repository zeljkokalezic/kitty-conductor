"""The autopilot loop: reconcile runs, read lanes from spec-kitty, decide, act.

Agents work the native spec-kitty way (see agents.py):

  planned --`agent action implement` + agent--> in_progress --agent: move-task--> for_review
  for_review --`agent action review` + agent--> in_review --agent: move-task--> approved | planned (rework)

The conductor decides who works on what and when, watches the lanes after each run, nudges a session
that ended without handing the WP on, and flags or blocks what needs a human. Its own lane changes
(block, unblock, the for_review fallback) go through `spec-kitty orchestrator-api`.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import health, usage
from .agents import CHAT_PROMPT, FINISH, NUDGE_PROMPT, SERVICE_BIN, ClaudeAdapter, Sandbox
from .config import Config
from .kitty import Kitty, KittyError
from .runner import Runner
from .services import Services
from .state import Run, State

log = logging.getLogger("conductor")

ACTOR = "kitty-conductor"
DONE_LANES = {"approved", "done", "canceled"}
NEEDS_HUMAN = "needs_human"
CHAT_WAITING = "the agent replied and is waiting for you (see its last message)"
# Where a run should have left the WP. A run that ended with the WP still in its starting lane gets nudged.
HANDED_ON = {"implement": {"for_review", "in_review", "approved", "done", "blocked", "canceled"},
             "review": {"approved", "done", "planned", "in_progress", "blocked", "canceled"}}


def run_outcome(role: str, lane: str) -> dict:
    """What a finished run achieved, read from the lane it left the WP in."""
    if role == "review":
        verdict = {"approved": "approved", "done": "approved", "planned": "changes_requested",
                   "in_progress": "changes_requested"}.get(lane)
        return {"lane": lane, **({"verdict": verdict} if verdict else {})}
    status = "done" if lane in ("for_review", "in_review", "approved", "done") else \
        "blocked" if lane == "blocked" else None
    return {"lane": lane, **({"status": status} if status else {})}


def kitty_safe(text: str) -> str:
    """spec-kitty's issue-matrix gate reads every `#123` in tasks/*.md as a GitHub issue and then refuses
    approval until the issue has a verdict. Never write one: 'run #12' becomes 'run 12'."""
    import re
    return re.sub(r"#(?=\d)", "", text)


def _one_line(text: str | None, limit: int = 900) -> str:
    """Activity Log entries are single markdown list lines: drop tags, collapse whitespace, trim."""
    import re
    t = re.sub(r"</?(status|reason|verdict|feedback)>", " ", text or "")
    t = " ".join(t.split())
    return t if len(t) <= limit else t[: limit - 1] + "…"


@dataclass
class WPInfo:
    wp_id: str
    lane: str
    deps: list[str]
    title: str = ""
    cycles: int = 0          # rejections recorded by spec-kitty
    forgiven: int = 0        # rejections forgiven by an Unblock in the dashboard
    lane_id: str | None = None
    ready: bool = False


@dataclass
class Snapshot:
    project: str
    mission: str
    wps: list[WPInfo]
    summary: dict
    events_mtime: float
    fetched_at: float = field(default_factory=time.time)
    error: str | None = None

    @property
    def complete(self) -> bool:
        return bool(self.wps) and all(w.lane in DONE_LANES for w in self.wps) \
            and any(w.lane in ("approved", "done") for w in self.wps)


@dataclass
class Action:
    # implement | rework | review | submit | verdict | nudge | block | flag | complete
    kind: str
    wp: str | None = None
    agent: str | None = None
    reason: str = ""
    run_id: int | None = None


def _ended_run_action(w: WPInfo, run: Run, nudges: int, max_nudges: int) -> Action:
    """Our agent run for this WP has ended and the WP is still in the lane the run started from."""
    if run.status == "killed":
        return Action("flag", w.wp_id, reason=f"run #{run.id} was stopped ({run.error or 'killed'})")
    if nudges < max_nudges:
        return Action("nudge", w.wp_id, run.agent, run_id=run.id,
                      reason=f"your session ended ({run.status}) but {w.wp_id} is still {w.lane}.")
    if run.role == "implement":  # last resort: the conductor tries the for_review hand-off itself
        return Action("submit", w.wp_id, run.agent, run_id=run.id)
    return Action("flag", w.wp_id, reason=f"{run.agent} ended {nudges + 1}x without recording a review verdict")


def decide(snap: Snapshot, latest: dict[str, Run | None], nudges: dict[str, int], flags: dict[str, dict],
           cfg: Config, capacity: dict[str, int], healthy: dict[str, bool], busy_lanes: set[str]) -> list[Action]:
    """Pure decision table for one mission. No I/O, so it is unit-tested directly."""
    if snap.complete:
        return [Action("complete", reason="all work packages approved")]
    actions: list[Action] = []
    cap = dict(capacity)
    busy = set(busy_lanes)
    limit = cfg.limits.max_review_cycles
    for w in sorted(snap.wps, key=lambda w: w.wp_id):
        run = latest.get(w.wp_id)
        if (run and run.active) or w.wp_id in flags:
            continue
        if w.lane_id and w.lane_id in busy:
            continue  # another WP is running in the same lane worktree
        n = nudges.get(w.wp_id, 0)
        over = w.cycles - w.forgiven >= limit

        if w.lane == "planned":
            if over:
                actions.append(Action("block", w.wp_id, reason=f"{w.cycles} review rejections (limit {limit})"))
                continue
            if not w.ready:
                continue
            # A rejected WP comes back as planned; spec-kitty then gives the implementer its fix-mode prompt.
            kind, agent = ("rework" if w.cycles else "implement"), cfg.routing.implement
        elif w.lane in ("claimed", "in_progress"):
            if run is None:
                continue  # claimed outside the conductor: leave it alone (dashboard offers Adopt)
            if run.role == "review":  # rejected to in_progress (older flow): rework in place
                if over:
                    actions.append(Action("block", w.wp_id, reason=f"{w.cycles} review rejections (limit {limit})"))
                    continue
                kind, agent = "rework", cfg.routing.implement
            elif run.kind == "chat":
                actions.append(Action("flag", w.wp_id, reason=CHAT_WAITING))
                continue
            else:
                act = _ended_run_action(w, run, n, cfg.limits.max_nudges)
                if act.kind != "nudge":
                    actions.append(act)
                    continue
                kind, agent = "nudge", run.agent
        elif w.lane == "for_review":
            if run and run.role == "review":
                actions.append(Action("flag", w.wp_id, reason="review run ended but the WP is still for_review"))
                continue
            kind, agent = "review", cfg.routing.review
        elif w.lane == "in_review":
            if run is None or run.role != "review":
                continue  # someone else is reviewing
            if run.kind == "chat":
                actions.append(Action("flag", w.wp_id, reason=CHAT_WAITING))
                continue
            act = _ended_run_action(w, run, n, cfg.limits.max_nudges)
            if act.kind != "nudge":
                actions.append(act)
                continue
            kind, agent = "nudge", run.agent
        elif w.lane == "blocked":
            if run is not None and run.kind == "chat":
                actions.append(Action("flag", w.wp_id, reason=CHAT_WAITING))
            elif run is not None:  # our agent gave up and moved it to blocked
                actions.append(Action("flag", w.wp_id, reason=f"{run.agent} moved {w.wp_id} to blocked: "
                                                               f"{_one_line(run.summary, 300) or 'no reason given'}"))
            continue
        else:
            continue

        if not healthy.get(agent, False) or cap.get(agent, 0) <= 0:
            continue
        cap[agent] -= 1
        if w.lane_id:
            busy.add(w.lane_id)
        actions.append(Action(kind, w.wp_id, agent, reason=run and kind == "nudge" and
                              f"your session ended ({run.status}) but {w.wp_id} is still {w.lane}." or "",
                              run_id=run.id if run and kind == "nudge" else None))
    return actions


class Scheduler:
    def __init__(self, cfg: Config, cfg_path: Path, state: State, kitty: Kitty, runner: Runner):
        self.cfg = cfg
        self.cfg_path = cfg_path
        self.state = state
        self.kitty = kitty
        self.runner = runner
        self.services = Services(state, cfg.data_dir)
        self.snapshots: dict[tuple[str, str], Snapshot] = {}
        self.missions: dict[str, list[dict]] = {}
        self._missions_at = 0.0
        self.health: dict[str, health.Health] = {}
        self.usage: dict[str, usage.Usage] = {}   # Claude plan limits per agent (newest of poll / run logs)
        self._polled: dict[str, usage.Usage] = {}  # by binary: the last `claude -p /usage` reading
        self._usage_lock = asyncio.Lock()
        self.next_tick_at = 0.0
        self.usage_next_at = 0.0                   # when the next `/usage` poll is due (shown as a countdown)
        self._usage_wake = asyncio.Event()
        self.version = 0
        self._changed = asyncio.Condition()
        self._write_lock = asyncio.Lock()   # one spec-kitty state change at a time
        self._stale: set[tuple[str, str]] = set()
        self.reviews_dir = cfg.data_dir / "reviews"
        # WPs being prepared for a run (spec-kitty's action can take seconds): never dispatch them twice.
        self.dispatching: set[tuple[str, str, str]] = set()

    # ---- helpers -------------------------------------------------------------
    def project_path(self, project: str) -> Path:
        return self.cfg.project(project).path

    def adapter(self, agent: str) -> ClaudeAdapter:
        return ClaudeAdapter(self.cfg.agents[agent], self.cfg.permissions)

    def sandbox(self, project: str, mission: str, run_id: int) -> Sandbox:
        return Sandbox(read_only=[self.kitty.mission_dir(self.project_path(project), mission)],
                       scratch=self.cfg.data_dir / "scratch" / str(run_id))

    def policy(self, agent: str) -> dict:
        return self.cfg.policy.for_agent(agent)

    def invalidate(self, project: str, mission: str) -> None:
        self._stale.add((project, mission))

    async def bump(self) -> None:
        async with self._changed:
            self.version += 1
            self._changed.notify_all()

    async def wait_change(self, since: int, timeout: float = 20) -> int:
        async with self._changed:
            try:
                await asyncio.wait_for(self._changed.wait_for(lambda: self.version > since), timeout)
            except TimeoutError:
                pass
            return self.version

    async def _kitty(self, fn, *args):
        """Run a state-changing spec-kitty call, serialized (each one commits to git)."""
        async with self._write_lock:
            return await asyncio.to_thread(fn, *args)

    # ---- reads ---------------------------------------------------------------
    async def refresh_missions(self, force: bool = False) -> None:
        if not force and time.time() - self._missions_at < 60:
            return
        for p in self.cfg.projects:
            try:
                self.missions[p.name] = await asyncio.to_thread(self.kitty.missions, p.path)
            except Exception as e:  # keep the last good list
                log.warning("mission list for %s failed: %s", p.name, e)
        self._missions_at = time.time()

    def _load_snapshot(self, project: str, mission: str) -> Snapshot:
        path = self.project_path(project)
        mtime = self.kitty.events_mtime(path, mission)
        try:
            data = self.kitty.mission_state(path, mission)
        except KittyError as e:
            return Snapshot(project, mission, [], {}, mtime, error=str(e))
        titles = self.kitty.wp_titles(path, mission)
        cycles = self.kitty.review_cycles(path, mission)
        lanes = self.kitty.lane_map(path, mission)
        forgiven = self.state.forgiven(project, mission)
        lane_of = {w["wp_id"]: w["lane"] for w in data["work_packages"]}
        wps = []
        for w in data["work_packages"]:
            deps = w.get("dependencies") or []
            wps.append(WPInfo(
                wp_id=w["wp_id"], lane=w["lane"], deps=deps, title=titles.get(w["wp_id"], ""),
                cycles=cycles.get(w["wp_id"], 0), forgiven=forgiven.get(w["wp_id"], 0),
                lane_id=lanes.get(w["wp_id"]),
                # Same rule as `orchestrator-api list-ready`: planned and every dependency approved/done.
                ready=w["lane"] == "planned" and all(lane_of.get(d) in ("approved", "done") for d in deps),
            ))
        return Snapshot(project, mission, wps, data.get("summary") or {}, mtime)

    async def snapshot(self, project: str, mission: str) -> Snapshot:
        key = (project, mission)
        snap = self.snapshots.get(key)
        mtime = self.kitty.events_mtime(self.project_path(project), mission)
        if snap is None or key in self._stale or snap.events_mtime != mtime or time.time() - snap.fetched_at > 120:
            self._stale.discard(key)
            snap = await asyncio.to_thread(self._load_snapshot, project, mission)
            self.snapshots[key] = snap
        return snap

    async def refresh_health(self) -> None:
        results = await asyncio.gather(*(asyncio.to_thread(health.check, a) for a in self.cfg.agents.values()))
        self.health = dict(zip(self.cfg.agents, results))
        recent = self.state.runs(limit=40)
        for name, acfg in self.cfg.agents.items():
            if acfg.health == "strata":
                continue  # local model: no plan limits
            logs = [(r.id, Path(r.log_path)) for r in recent if r.agent == name and r.log_path][:8]
            from_runs = await asyncio.to_thread(usage.latest, logs)
            polled = self._polled.get(acfg.binary)
            u = max((x for x in (from_runs, polled) if x and x.windows), key=lambda x: x.at, default=polled)
            if not u or not u.windows:
                if self.health[name].ok:
                    err = (u.error if u else None) or "waiting for the first usage reading"
                    self.health[name] = health.Health(False, err)
                if u:
                    self.usage[name] = u
                continue
            if u:
                if polled and polled.error and u is not polled:
                    u.error = polled.error
                self.usage[name] = u
                stale = time.time() - u.at > 3 * max(15, self.cfg.limits.usage_poll_seconds)
                if stale and self.health[name].ok:
                    self.health[name] = health.Health(False, "waiting for a fresh usage reading")
                    continue
                if u.limited and self.health[name].ok:
                    until = time.strftime("%H:%M", time.localtime(u.resets_at)) if u.resets_at else "reset"
                    self.health[name] = health.Health(False, f"usage limit reached until {until}")

    # ---- loop ----------------------------------------------------------------
    async def refresh_usage(self) -> None:
        """Poll `claude -p /usage` once per distinct Claude binary (claude-strata runs a local model)."""
        async with self._usage_lock:
            binaries = {a.binary for a in self.cfg.agents.values() if a.health != "strata"}
            for b in binaries:
                prev = self._polled.get(b)
                u = await asyncio.to_thread(usage.poll, b, self.cfg.data_dir)
                if not u.windows and prev and prev.windows:  # keep the last good reading, show the error
                    u = usage.Usage(prev.windows, prev.status, prev.resets_at, prev.at, None, prev.source, u.error)
                self._polled[b] = u
            await self.refresh_health()
            await self.bump()

    async def usage_forever(self) -> None:
        while True:
            try:
                await self.refresh_usage()
            except Exception:
                log.exception("usage poll failed")
            interval = max(15, self.cfg.limits.usage_poll_seconds)
            self.usage_next_at = time.time() + interval
            await self.bump()
            self._usage_wake.clear()
            try:  # a manual refresh restarts the countdown
                await asyncio.wait_for(self._usage_wake.wait(), interval)
            except TimeoutError:
                pass

    def usage_now(self) -> None:
        """Dashboard ↻: poll right away and restart the countdown."""
        self._usage_wake.set()

    async def run_forever(self) -> None:
        self._usage_task = asyncio.create_task(self.usage_forever())
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("tick failed")
            await asyncio.sleep(self.cfg.limits.tick_seconds)

    async def tick(self) -> None:
        for rid in await asyncio.to_thread(self.runner.reap, self.cfg.limits.run_timeout_min):
            r = self.state.run(rid)
            acfg = self.cfg.agents.get(r.agent) if r else None
            if r and acfg and acfg.health == "strata" and r.cost_usd:
                # Claude Code prices tokens as if a Claude model ran them; a local Strata model costs nothing.
                self.state.update_run(rid, cost_usd=None)
                r = self.state.run(rid)
            if r:
                await self._log_ended(r)
        await asyncio.to_thread(self.services.refresh)
        await self.refresh_health()
        await self.refresh_missions()
        await self.deliver_messages()
        keys = [(p, m["mission_slug"]) for p, ms in self.missions.items() for m in ms]
        await asyncio.gather(*(self.snapshot(p, m) for p, m in keys))
        for p, m in keys:
            enabled, _ = self.state.autopilot(p, m)
            if enabled:
                await self.autopilot_step(p, m)
        self.next_tick_at = time.time() + self.cfg.limits.tick_seconds  # shown as the live countdown
        await self.bump()

    async def _log_ended(self, r: Run) -> None:
        """Record where the run left the WP: the lane is the agent's real outcome."""
        try:
            data = await asyncio.to_thread(self.kitty.mission_state, self.project_path(r.project), r.mission)
            lane = next((w["lane"] for w in data["work_packages"] if w["wp_id"] == r.wp), "?")
        except KittyError:
            lane = "?"
        out = run_outcome(r.role, lane)
        self.state.update_run(r.id, outcome=out)
        cost = f", ${r.cost_usd:.2f}" if r.cost_usd else ""
        ok = r.status == "succeeded" and lane in HANDED_ON[r.role]
        if r.kind == "chat":
            self.state.log(f"{r.agent} replied (run {r.id}, {r.status}) → {r.wp} is {lane}{cost}",
                           project=r.project, mission=r.mission, wp=r.wp)
        else:
            self.state.log(f"run {r.id} {r.role} by {r.agent} {r.status} → {r.wp} is {lane}{cost}",
                           level="info" if ok else "warn", project=r.project, mission=r.mission, wp=r.wp)
        if ok and r.status == "succeeded":
            what = {"for_review": "implementation handed to review", "approved": "review: approved",
                    "planned": "review: changes requested", "in_progress": "review: changes requested",
                    "blocked": "moved to blocked"}.get(lane, f"left the WP in {lane}")
            await self.history(r.project, r.mission, r.wp, r.agent,
                               f"Kitty Conductor run #{r.id} ({r.kind} {r.role}): {what}. {_one_line(r.summary, 700)}")
        if lane in ("approved", "done", "canceled"):
            n = await asyncio.to_thread(self.services.stop_for_wp, r.project, r.mission, r.wp)
            if n:
                self.state.log(f"stopped {n} service(s): {r.wp} is {lane}", project=r.project, mission=r.mission, wp=r.wp)
        if r.role == "implement" and lane in ("approved", "done"):
            # Allowlists are globs, so a determined agent could word its way past them: check the outcome.
            self.flag(r.project, r.mission, r.wp, f"implementer {r.agent} moved its own WP to {lane} (run #{r.id}); "
                                                  "it was never reviewed")
        if r.role == "review" and out.get("verdict"):
            self.state.log(f"review verdict: {out['verdict']} by {r.agent}",
                           level="info" if out["verdict"] == "approved" else "warn",
                           project=r.project, mission=r.mission, wp=r.wp)
        self.invalidate(r.project, r.mission)

    async def autopilot_step(self, project: str, mission: str) -> None:
        snap = await self.snapshot(project, mission)
        if snap.error:
            return
        latest = {w.wp_id: self.state.current_run(project, mission, w.wp_id) for w in snap.wps}
        nudges = {w.wp_id: self.state.nudges_since_primary(project, mission, w.wp_id) for w in snap.wps}
        active = self.state.runs(active=True)
        capacity = {a: c.max_parallel - sum(1 for r in active if r.agent == a) for a, c in self.cfg.agents.items()}
        busy = {w.lane_id for w in snap.wps if w.lane_id and latest.get(w.wp_id) and latest[w.wp_id].active}
        healthy = {a: h.ok for a, h in self.health.items()}
        flags = self.state.flags(project, mission)
        flags = {**flags, **{wp: {} for p, m, wp in self.dispatching if (p, m) == (project, mission)}}
        for act in decide(snap, latest, nudges, flags, self.cfg, capacity, healthy, busy):
            await self.execute(project, mission, act)

    async def execute(self, project: str, mission: str, act: Action) -> None:
        if act.kind == "complete":
            self.state.set_autopilot(project, mission, False, "ready_for_accept")
            self.state.log("all work packages approved: autopilot off, ready for `spec-kitty accept`",
                           project=project, mission=mission)
        elif act.kind == "flag":
            self.flag(project, mission, act.wp, act.reason)
        elif act.kind == "block":
            await self.block(project, mission, act.wp, act.reason)
        elif act.kind == "implement":
            await self.implement(project, mission, act.wp, act.agent)
        elif act.kind == "rework":
            await self.implement(project, mission, act.wp, act.agent, kind="rework")
        elif act.kind == "review":
            await self.review(project, mission, act.wp, act.agent)
        elif act.kind == "submit":
            await self.submit(project, mission, act.wp, act.run_id)
        elif act.kind == "nudge":
            await self.nudge(project, mission, act.wp, act.run_id, act.reason)
        self.invalidate(project, mission)

    # ---- messages from the dashboard ----------------------------------------
    async def deliver_messages(self) -> None:
        """Send queued dashboard messages by resuming the WP's latest agent session. A message to a busy
        agent waits until its run ends."""
        pending = self.state.messages(status="pending", limit=100)
        for key in dict.fromkeys((m["project"], m["mission"], m["wp"]) for m in reversed(pending)):
            if key in self.dispatching:
                continue
            cur = self.state.current_run(*key)
            if cur and cur.active:
                continue
            self.dispatching.add(key)
            try:
                await self._deliver(*key, [m for m in reversed(pending) if (m["project"], m["mission"], m["wp"]) == key])
            except Exception as e:  # never let one bad delivery stop the loop
                log.exception("message delivery failed")
                for m in pending:
                    if (m["project"], m["mission"], m["wp"]) == key:
                        self.state.update_message(m["id"], status="failed", error=str(e)[:300])
            finally:
                self.dispatching.discard(key)

    async def _deliver(self, project: str, mission: str, wp: str, msgs: list[dict]) -> None:
        def fail(err: str) -> None:
            for m in msgs:
                self.state.update_message(m["id"], status="failed", error=err)
            self.state.log(f"message not delivered: {err}", level="warn", project=project, mission=mission, wp=wp)

        parent = next((r for r in self.state.runs(project=project, mission=mission, wp=wp, limit=50)
                       if r.session_id and r.workspace), None)
        if not parent:
            return fail("no agent session for this WP yet: dispatch an agent first")
        h = self.health.get(parent.agent)
        if h and not h.ok:
            return  # stays pending until the agent is ready again
        self.invalidate(project, mission)
        snap = await self.snapshot(project, mission)
        lane = next((w.lane for w in snap.wps if w.wp_id == wp), None)
        if lane == "blocked" and parent.role == "implement":
            # spec-kitty allows blocked -> in_progress only; the agent hands on from there when you're done.
            try:
                await self._kitty(self.kitty.resume_blocked, self.project_path(project), mission, wp, parent.agent,
                                  self.policy(parent.agent), "Kitty Conductor: owner is working with the agent")
            except KittyError as e:
                return fail(f"could not reopen the blocked WP ({e.code}): {e.message[:200]}")
            self.invalidate(project, mission)
        self.state.clear_flag(project, mission, wp)
        text = "\n\n".join(m["text"] for m in msgs)
        run_id = self.state.add_run(project=project, mission=mission, wp=wp, role=parent.role, kind="chat",
                                    parent_id=parent.id, agent=parent.agent, session_id=parent.session_id,
                                    workspace=parent.workspace, prompt_file=parent.prompt_file,
                                    meta={**parent.info, "message": text})
        ok = self._launch(run_id, self.adapter(parent.agent).resume(
            parent.role, CHAT_PROMPT.format(message=text, service=SERVICE_BIN), Path(parent.workspace),
            parent.session_id, self.sandbox(project, mission, run_id)))
        for m in msgs:
            self.state.update_message(m["id"], status="sent" if ok else "failed", run_id=run_id, sent_at=time.time())
        self.state.log(f"you → {parent.agent} (run {run_id}): {_one_line(text, 160)}",
                       project=project, mission=mission, wp=wp)
        await self.history(project, mission, wp, "owner", f"Owner to {parent.agent} via the Kitty Conductor "
                                                          f"dashboard (run {run_id}): {_one_line(text, 600)}")
        await self.bump()

    # ---- activity log --------------------------------------------------------
    async def history(self, project: str, mission: str, wp: str, agent: str, note: str) -> None:
        """Best effort: a failed Activity Log write is logged, never blocks the loop."""
        note = kitty_safe(note)
        try:
            await self._kitty(self.kitty.add_history, self.project_path(project), mission, wp, agent, note)
        except (KittyError, OSError) as e:
            self.state.log(f"could not write Activity Log: {getattr(e, 'message', e)}"[:300], level="warn",
                           project=project, mission=mission, wp=wp)

    # ---- outcomes ------------------------------------------------------------
    def flag(self, project: str, mission: str, wp: str, reason: str) -> None:
        self.state.set_flag(project, mission, wp, NEEDS_HUMAN, reason)
        self.state.log(f"needs human: {reason}", level="warn", project=project, mission=mission, wp=wp)

    async def block(self, project: str, mission: str, wp: str, reason: str) -> None:
        try:
            await self._kitty(self.kitty.transition, self.project_path(project), mission, wp,
                              "blocked", ACTOR, f"Kitty Conductor: {reason}")
        except KittyError as e:
            self.flag(project, mission, wp, f"could not block ({e.code}): {reason}")
            return
        self.flag(project, mission, wp, f"moved to blocked: {reason}")
        await self.history(project, mission, wp, ACTOR, f"Kitty Conductor moved {wp} to blocked: {reason}")

    async def unblock(self, project: str, mission: str, wp: str, agent: str) -> int | None:
        """blocked -> in_progress, fresh review budget, and a new implementer session with the latest feedback.
        spec-kitty only allows blocked -> in_progress | canceled."""
        key = (project, mission, wp)
        if key in self.dispatching:
            return None
        self.dispatching.add(key)  # autopilot keeps its hands off until the new run is registered
        try:
            return await self._unblock(project, mission, wp, agent)
        finally:
            self.dispatching.discard(key)

    async def _unblock(self, project: str, mission: str, wp: str, agent: str) -> int | None:
        await self._kitty(self.kitty.resume_blocked, self.project_path(project), mission, wp, agent,
                          self.policy(agent), "Kitty Conductor: unblocked from dashboard")
        self.state.clear_flag(project, mission, wp)
        # Give the WP a fresh review-cycle budget, otherwise autopilot would re-block it at once.
        cycles = self.kitty.review_cycles(self.project_path(project), mission).get(wp, 0)
        self.state.forgive(project, mission, wp, cycles)
        self.state.log(f"unblocked → in_progress, handed to {agent}", project=project, mission=mission, wp=wp)
        await self.history(project, mission, wp, ACTOR, f"Unblocked from the Kitty Conductor dashboard: moved to "
                                                        f"in_progress with a fresh review budget, handed to {agent}.")
        self.invalidate(project, mission)
        return await self._dispatch_locked(project, mission, wp, "implement", agent, "rework", "")

    async def submit(self, project: str, mission: str, wp: str, run_id: int) -> None:
        """Implementer said done: in_progress -> for_review (spec-kitty's commit gate applies)."""
        run = self.state.run(run_id)
        try:
            await self._kitty(self.kitty.mark_subtasks_done, self.project_path(project), mission, wp)
            await self._kitty(self.kitty.submit_for_review, self.project_path(project), mission, wp, run.agent,
                              self.policy(run.agent), f"Implemented by {run.agent} (conductor run #{run.id})")
        except KittyError as e:
            if self.state.nudges_since_primary(project, mission, wp) >= self.cfg.limits.max_nudges:
                self.flag(project, mission, wp, f"for_review rejected ({e.code}): {e.message[:300]}")
            else:
                await self.nudge(project, mission, wp, run_id,
                                 f"spec-kitty refused to move {wp} to for_review: {e.code}: {e.message[:1500]}")
            return
        self.state.log(f"→ for_review (implemented by {run.agent})", project=project, mission=mission, wp=wp)
        await self.history(project, mission, wp, run.agent,
                           f"Kitty Conductor run #{run.id} ({run.kind}): implementation done, moved to for_review. "
                           f"{_one_line(run.summary)}")

    # ---- dispatch ------------------------------------------------------------
    def _launch(self, run_id: int, launch) -> bool:
        # Lets the agent reach this conductor (`kitty-conductor service start ...`).
        launch.env = {**(launch.env or {}), "KITTY_CONDUCTOR_URL": f"http://127.0.0.1:{self.cfg.port}"}
        try:
            self.runner.start(run_id, launch)
            return True
        except OSError as e:
            self.state.update_run(run_id, status="failed", error=str(e), ended_at=time.time())
            return False

    def _start_run(self, project: str, mission: str, wp: str, role: str, kind: str, agent: str,
                   workspace: Path, prompt: str, meta: dict, parent_id: int | None = None) -> int:
        sid = str(uuid.uuid4())
        run_id = self.state.add_run(project=project, mission=mission, wp=wp, role=role, kind=kind,
                                    parent_id=parent_id, agent=agent, session_id=sid, workspace=str(workspace),
                                    prompt_file=meta.get("prompt_path"), meta=meta)
        ok = self._launch(run_id, self.adapter(agent).start(role, prompt, workspace, sid,
                                                            self.sandbox(project, mission, run_id)))
        self.state.log(f"{kind} → {agent} (run #{run_id})" if ok else f"{kind} → {agent}: failed to start",
                       level="info" if ok else "error", project=project, mission=mission, wp=wp)
        return run_id

    def prior_reviews(self, project: str, mission: str, wp: str) -> list[Path]:
        """Earlier review-cycle artifacts for a WP (spec-kitty's, plus ones the conductor wrote before it
        switched to native reviews), oldest first."""
        tasks = self.kitty.mission_dir(self.project_path(project), mission) / "tasks"
        files = list(tasks.glob(f"{wp}-*/review-cycle-*.md"))
        files += list((self.reviews_dir / project / mission).glob(f"{wp}-cycle-*.md"))
        return sorted(files, key=lambda f: f.stat().st_mtime)

    def _preamble(self, project: str, mission: str, wp: str, role: str, info: dict, note: str = "") -> str:
        cmd = f"spec-kitty agent action {role} {wp} --mission {mission} --agent <you>"
        head = [f"# Kitty Conductor: {role} {wp}", "",
                f"The conductor already ran `{cmd}` for you (this is what /spec-kitty.{role} does) and you are "
                f"in the workspace it prepared: {info['workspace_path']}. Do not run that command again. "
                "Its output and the prompt file it wrote follow; treat them as authoritative and finish with "
                "the spec-kitty commands they give you."]
        if role == "review":
            prior = self.prior_reviews(project, mission, wp)
            if prior:
                head += ["", "Earlier review cycles for this WP (read them; say which issues are fixed, and do "
                             "not re-open settled points):", *[f"- {f}" for f in prior]]
        if note:
            head += ["", note]
        return "\n".join(head + ["", "## spec-kitty output", "", "```", info["stdout"].strip(), "```", "",
                                  f"## Prompt file `{info['prompt_path']}`", "", info["prompt"]])

    async def _dispatch(self, project: str, mission: str, wp: str, role: str, agent: str, kind: str,
                        note: str = "") -> int | None:
        key = (project, mission, wp)
        if key in self.dispatching:
            return None
        self.dispatching.add(key)
        try:
            return await self._dispatch_locked(project, mission, wp, role, agent, kind, note)
        finally:
            self.dispatching.discard(key)

    async def _dispatch_locked(self, project: str, mission: str, wp: str, role: str, agent: str, kind: str,
                               note: str) -> int | None:
        # spec-kitty's --agent is the claim identity; the conductor's agent name matches what it records on
        # its own transitions (block/unblock), so the claim and the action agree.
        path = self.project_path(project)
        try:
            info = await self._kitty(self.kitty.action, path, mission, wp, role, agent)
        except KittyError as e:
            m = re.search(r"already claimed for \w+ by '([^']+)'", e.message)
            if not m:
                self.flag(project, mission, wp, f"spec-kitty agent action {role} refused: {e.message[:300]}")
                return None
            # Taking over a claim made under another identity (Adopt, an earlier session): act as that claimant.
            self.state.log(f"{wp} is claimed by '{m.group(1)}': dispatching {agent} under that claim",
                           project=project, mission=mission, wp=wp)
            try:
                info = await self._kitty(self.kitty.action, path, mission, wp, role, m.group(1))
            except KittyError as e2:
                self.flag(project, mission, wp, f"spec-kitty agent action {role} refused: {e2.message[:300]}")
                return None
        meta = {k: v for k, v in info.items() if k != "prompt"}
        return self._start_run(project, mission, wp, role, kind, agent, Path(info["workspace_path"]),
                               self._preamble(project, mission, wp, role, info, note), meta)

    async def implement(self, project: str, mission: str, wp: str, agent: str, kind: str = "primary") -> int | None:
        return await self._dispatch(project, mission, wp, "implement", agent, kind)

    async def adopt(self, project: str, mission: str, wp: str, agent: str) -> int | None:
        """Take over a WP claimed outside the conductor, in its existing workspace."""
        return await self._dispatch(project, mission, wp, "implement", agent, "adopt",
                                    "Someone else started this work package. Inspect `git status` and "
                                    "`git log` first and continue from where they left off.")

    async def review(self, project: str, mission: str, wp: str, agent: str) -> int | None:
        return await self._dispatch(project, mission, wp, "review", agent, "primary")

    async def nudge(self, project: str, mission: str, wp: str, parent_id: int | None, problem: str = "") -> int | None:
        """Resume the agent's own session once with a short corrective message."""
        parent = self.state.run(parent_id) if parent_id else self.state.latest_run(project, mission, wp)
        if not parent or not parent.workspace or not parent.session_id:
            self.flag(project, mission, wp, "nothing to resume")
            return None
        run_id = self.state.add_run(project=project, mission=mission, wp=wp, role=parent.role, kind="nudge",
                                    parent_id=parent.id, agent=parent.agent, session_id=parent.session_id,
                                    workspace=parent.workspace, prompt_file=parent.prompt_file, meta=parent.info)
        snap = self.snapshots.get((project, mission))
        lane = next((w.lane for w in snap.wps if w.wp_id == wp), "?") if snap else "?"
        prompt = NUDGE_PROMPT.format(wp=wp, lane=lane, problem=problem, finish=FINISH[parent.role])
        self._launch(run_id, self.adapter(parent.agent).resume(parent.role, prompt, Path(parent.workspace),
                                                               parent.session_id,
                                                               self.sandbox(project, mission, run_id)))
        self.state.log(f"nudged {parent.agent} (run #{run_id}): {problem[:120]}",
                       project=project, mission=mission, wp=wp)
        return run_id

    async def dispatch(self, project: str, mission: str, wp: str, role: str, agent: str) -> int | None:
        """Manual dispatch from the dashboard."""
        if role == "review":
            return await self.review(project, mission, wp, agent)
        return await self.implement(project, mission, wp, agent)
