"""The autopilot loop: reconcile runs, read lanes from spec-kitty, decide, act.

All lane changes go through `spec-kitty orchestrator-api` with --actor/--policy, per spec-kitty's
"Build a Custom Orchestrator" guide (docs/guides/how-to/collaboration/build-custom-orchestrator.md):

  planned --start-implementation--> in_progress --(agent works, commits)--> transition for_review
  for_review --start-review--> in_review --(reviewer verdict)--> approved | in_progress (rework)
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import health
from .agents import (IMPLEMENT_PROMPT, NUDGE_PROMPT, PRIOR_REVIEW, REVIEW_PROMPT, REWORK_FEEDBACK,
                     ClaudeAdapter, Sandbox)
from .config import Config
from .kitty import Kitty, KittyError
from .runner import Runner
from .state import Run, State

log = logging.getLogger("conductor")

ACTOR = "kitty-conductor"
DONE_LANES = {"approved", "done", "canceled"}
NEEDS_HUMAN = "needs_human"
TAGS = {"implement": "<status>done</status> or <status>blocked</status><reason>…</reason>",
        "review": "<verdict>approved|changes_requested</verdict><feedback>…</feedback>"}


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
    """Our agent run for this WP has ended and the lane hasn't moved yet: what now?"""
    if run.status == "killed":
        return Action("flag", w.wp_id, reason=f"run #{run.id} was stopped ({run.error or 'killed'})")
    out = run.result
    if run.role == "implement":
        if out.get("status") == "done":
            return Action("submit", w.wp_id, run.agent, run_id=run.id)
        if out.get("status") == "blocked":
            return Action("block", w.wp_id, reason=f"implementer: {out.get('reason') or 'blocked'}")
    elif out.get("verdict"):
        return Action("verdict", w.wp_id, run.agent, run_id=run.id)
    if nudges >= max_nudges:
        return Action("flag", w.wp_id, reason=f"{run.agent} ended {nudges + 1}x without a usable "
                                              f"{'status' if run.role == 'implement' else 'verdict'} tag")
    return Action("nudge", w.wp_id, run.agent, run_id=run.id,
                  reason=f"your session ended ({run.status}) without the required final tag.")


def decide(snap: Snapshot, latest: dict[str, Run | None], nudges: dict[str, int], flags: dict[str, dict],
           cfg: Config, capacity: dict[str, int], healthy: dict[str, bool], busy_lanes: set[str]) -> list[Action]:
    """Pure decision table for one mission. No I/O, so it is unit-tested directly."""
    if snap.complete:
        return [Action("complete", reason="all work packages approved")]
    actions: list[Action] = []
    cap = dict(capacity)
    busy = set(busy_lanes)
    for w in sorted(snap.wps, key=lambda w: w.wp_id):
        run = latest.get(w.wp_id)
        if (run and run.active) or w.wp_id in flags:
            continue
        if w.lane_id and w.lane_id in busy:
            continue  # another WP is running in the same lane worktree
        n = nudges.get(w.wp_id, 0)

        if w.lane == "planned":
            if w.cycles - w.forgiven >= cfg.limits.max_review_cycles:
                actions.append(Action("block", w.wp_id,
                                      reason=f"{w.cycles} review rejections (limit {cfg.limits.max_review_cycles})"))
                continue
            if not w.ready:
                continue
            kind, agent = "implement", cfg.routing.implement
        elif w.lane in ("claimed", "in_progress"):
            if run is None:
                continue  # claimed outside the conductor: leave it alone (dashboard offers Adopt)
            if run.role == "review":
                if run.result.get("verdict") != "changes_requested":
                    continue  # moved back by someone else
                if w.cycles - w.forgiven >= cfg.limits.max_review_cycles:
                    actions.append(Action("block", w.wp_id,
                                          reason=f"{w.cycles} review rejections (limit {cfg.limits.max_review_cycles})"))
                    continue
                kind, agent = "rework", cfg.routing.implement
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
            act = _ended_run_action(w, run, n, cfg.limits.max_nudges)
            if act.kind != "nudge":
                actions.append(act)
                continue
            kind, agent = "nudge", run.agent
        else:
            continue

        if not healthy.get(agent, False) or cap.get(agent, 0) <= 0:
            continue
        cap[agent] -= 1
        if w.lane_id:
            busy.add(w.lane_id)
        reason = "your session ended without the required final tag." if kind == "nudge" else ""
        actions.append(Action(kind, w.wp_id, agent, reason=reason,
                              run_id=run.id if run and kind in ("nudge", "rework") else None))
    return actions


class Scheduler:
    def __init__(self, cfg: Config, cfg_path: Path, state: State, kitty: Kitty, runner: Runner):
        self.cfg = cfg
        self.cfg_path = cfg_path
        self.state = state
        self.kitty = kitty
        self.runner = runner
        self.snapshots: dict[tuple[str, str], Snapshot] = {}
        self.missions: dict[str, list[dict]] = {}
        self._missions_at = 0.0
        self.health: dict[str, health.Health] = {}
        self.version = 0
        self._changed = asyncio.Condition()
        self._write_lock = asyncio.Lock()   # one spec-kitty state change at a time
        self._stale: set[tuple[str, str]] = set()
        self.reviews_dir = cfg.data_dir / "reviews"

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

    # ---- loop ----------------------------------------------------------------
    async def run_forever(self) -> None:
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
                cost = f", ${r.cost_usd:.2f}" if r.cost_usd else ""
                tag = r.result.get("status") or r.result.get("verdict") or "no tag"
                self.state.log(f"run #{r.id} {r.role} by {r.agent} {r.status} ({tag}{cost})",
                               level="info" if r.status == "succeeded" else "warn",
                               project=r.project, mission=r.mission, wp=r.wp)
                self.invalidate(r.project, r.mission)
        await self.refresh_health()
        await self.refresh_missions()
        keys = [(p, m["mission_slug"]) for p, ms in self.missions.items() for m in ms]
        await asyncio.gather(*(self.snapshot(p, m) for p, m in keys))
        for p, m in keys:
            enabled, _ = self.state.autopilot(p, m)
            if enabled:
                await self.autopilot_step(p, m)
        await self.bump()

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
            await self.rework(project, mission, act.wp, act.agent, act.run_id)
        elif act.kind == "review":
            await self.review(project, mission, act.wp, act.agent)
        elif act.kind == "submit":
            await self.submit(project, mission, act.wp, act.run_id)
        elif act.kind == "verdict":
            await self.verdict(project, mission, act.wp, act.run_id)
        elif act.kind == "nudge":
            await self.nudge(project, mission, act.wp, act.run_id, act.reason)
        self.invalidate(project, mission)

    # ---- activity log --------------------------------------------------------
    async def history(self, project: str, mission: str, wp: str, agent: str, note: str) -> None:
        """Best effort: a failed Activity Log write is logged, never blocks the loop."""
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
        review = next((r for r in self.state.runs(project=project, mission=mission, wp=wp, limit=50)
                       if r.role == "review" and r.result.get("verdict") == "changes_requested"), None)
        return await self.rework(project, mission, wp, agent, review.id if review else None)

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

    async def verdict(self, project: str, mission: str, wp: str, run_id: int) -> None:
        """Reviewer gave a verdict: record it with --review-result-json."""
        run = self.state.run(run_id)
        out, info = run.result, run.info
        cycle = info.get("cycle", 1)
        fb = self.reviews_dir / project / mission / f"{wp}-cycle-{cycle}.md"
        fb.parent.mkdir(parents=True, exist_ok=True)
        fb.write_text(f"# {wp} review cycle {cycle}: {out['verdict']}\n\nReviewer: {run.agent} "
                      f"(conductor run #{run.id})\n\n{out.get('feedback') or ''}\n")
        try:
            await self._kitty(self.kitty.record_verdict, self.project_path(project), mission, wp, run.agent,
                              self.policy(run.agent), out["verdict"], info.get("review_ref") or f"review/{wp}/cycle-{cycle}",
                              fb, f"Review by {run.agent} (conductor run #{run.id})")
        except KittyError as e:
            self.flag(project, mission, wp, f"could not record verdict {out['verdict']} ({e.code}): {e.message[:300]}")
            return
        await self.history(project, mission, wp, run.agent,
                           f"Review cycle {cycle} by {run.agent} (Kitty Conductor run #{run.id}): "
                           f"{out['verdict'].replace('_', ' ')}. Feedback: {fb}. {_one_line(out.get('feedback'), 600)}")
        self.state.log(f"review verdict: {out['verdict']} by {run.agent}",
                       level="info" if out["verdict"] == "approved" else "warn",
                       project=project, mission=mission, wp=wp)

    # ---- dispatch ------------------------------------------------------------
    def _launch(self, run_id: int, launch) -> bool:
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

    def prior_feedback(self, project: str, mission: str, wp: str) -> tuple[int, Path, str] | None:
        """Newest review feedback for a WP, from spec-kitty's own review-cycle artifacts
        (tasks/WPxx-*/review-cycle-N.md, written by reviews done outside the conductor) or ours."""
        tasks = self.kitty.mission_dir(self.project_path(project), mission) / "tasks"
        cands = list(tasks.glob(f"{wp}-*/review-cycle-*.md"))
        cands += list((self.reviews_dir / project / mission).glob(f"{wp}-cycle-*.md"))
        if not cands:
            return None
        newest = max(cands, key=lambda f: f.stat().st_mtime)
        try:
            cycle = int(newest.stem.rsplit("-", 1)[-1])
        except ValueError:
            cycle = 0
        return cycle, newest, newest.read_text()[:20000]

    def _feedback_section(self, project: str, mission: str, wp: str) -> str:
        """Earlier rejections must reach the implementer even when they happened outside the conductor."""
        snap = self.snapshots.get((project, mission))
        w = next((x for x in snap.wps if x.wp_id == wp), None) if snap else None
        fb = self.prior_feedback(project, mission, wp)
        if not fb or not (w and w.cycles):
            return ""
        cycle, path, text = fb
        if "approved" in text[:400].lower() and "changes" not in text[:400].lower():
            return ""
        return REWORK_FEEDBACK.format(cycle=cycle, feedback=f"Source: `{path}`\n\n{text}")

    def _implement_prompt(self, mission: str, wp: str, project: str, info: dict, feedback: str = "") -> str:
        if not feedback:
            feedback = self._feedback_section(project, mission, wp)
        return IMPLEMENT_PROMPT.format(
            wp=wp, mission=mission, workspace=info["workspace_path"], branch=info.get("lane_branch") or "current",
            mission_dir=self.kitty.mission_dir(self.project_path(project), mission),
            wp_body=Path(info["prompt_path"]).read_text(), feedback=feedback)

    async def implement(self, project: str, mission: str, wp: str, agent: str) -> int | None:
        try:
            info = await self._kitty(self.kitty.start_implementation, self.project_path(project), mission, wp,
                                     agent, self.policy(agent))
        except KittyError as e:
            self.flag(project, mission, wp, f"start-implementation refused ({e.code}): {e.message[:300]}")
            return None
        return self._start_run(project, mission, wp, "implement", "primary", agent, Path(info["workspace_path"]),
                               self._implement_prompt(mission, wp, project, info), info)

    async def rework(self, project: str, mission: str, wp: str, agent: str, review_run_id: int | None) -> int | None:
        """WP came back from review as in_progress: fresh implementer session with the feedback."""
        try:
            info = await asyncio.to_thread(self.kitty.resolve_workspace, self.project_path(project), mission, wp)
        except KittyError as e:
            self.flag(project, mission, wp, f"cannot resolve workspace for rework: {e.message[:300]}")
            return None
        review = self.state.run(review_run_id) if review_run_id else None
        if review:
            feedback = REWORK_FEEDBACK.format(cycle=review.info.get("cycle", "?"),
                                              feedback=review.result.get("feedback") or "(the reviewer gave no details)")
        else:  # rejected outside the conductor: use spec-kitty's review-cycle artifact
            feedback = self._feedback_section(project, mission, wp)
        return self._start_run(project, mission, wp, "implement", "rework", agent, Path(info["workspace_path"]),
                               self._implement_prompt(mission, wp, project, info, feedback), info,
                               parent_id=review_run_id)

    async def adopt(self, project: str, mission: str, wp: str, agent: str) -> int | None:
        """Take over a WP claimed outside the conductor, in its existing workspace."""
        try:
            info = await asyncio.to_thread(self.kitty.resolve_workspace, self.project_path(project), mission, wp)
        except KittyError as e:
            self.flag(project, mission, wp, f"cannot adopt: {e.message[:300]}")
            return None
        note = ("\n## Note\nSomeone else started this work package. Inspect `git status` and `git log` first and "
                "continue from where they left off.\n")
        note = self._feedback_section(project, mission, wp) + note
        return self._start_run(project, mission, wp, "implement", "adopt", agent, Path(info["workspace_path"]),
                               self._implement_prompt(mission, wp, project, info, note), info)

    def _prior_review_section(self, project: str, mission: str, wp: str, w: WPInfo | None) -> str:
        fb = self.prior_feedback(project, mission, wp)
        if not fb or not (w and w.cycles):
            return ""
        cycle, path, text = fb
        return PRIOR_REVIEW.format(cycle=cycle, path=path, feedback=text)

    async def review(self, project: str, mission: str, wp: str, agent: str) -> int | None:
        path = self.project_path(project)
        snap = await self.snapshot(project, mission)
        w = next((x for x in snap.wps if x.wp_id == wp), None)
        cycle = (w.cycles if w else 0) + 1
        review_ref = f"review/{wp}/cycle-{cycle}"
        try:
            info = await asyncio.to_thread(self.kitty.resolve_workspace, path, mission, wp)
            await self._kitty(self.kitty.start_review, path, mission, wp, agent, self.policy(agent), review_ref)
        except KittyError as e:
            self.flag(project, mission, wp, f"start-review refused ({e.code}): {e.message[:300]}")
            return None
        prompt = REVIEW_PROMPT.format(
            wp=wp, mission=mission, workspace=info["workspace_path"], branch=info.get("lane_branch") or "current",
            base=info.get("lane_base_ref") or "main", mission_dir=self.kitty.mission_dir(path, mission),
            wp_body=Path(info["prompt_path"]).read_text(), prior=self._prior_review_section(project, mission, wp, w))
        return self._start_run(project, mission, wp, "review", "primary", agent, Path(info["workspace_path"]),
                               prompt, {**info, "review_ref": review_ref, "cycle": cycle})

    async def nudge(self, project: str, mission: str, wp: str, parent_id: int | None, problem: str = "") -> int | None:
        """Resume the agent's own session once with a short corrective message."""
        parent = self.state.run(parent_id) if parent_id else self.state.latest_run(project, mission, wp)
        if not parent or not parent.workspace or not parent.session_id:
            self.flag(project, mission, wp, "nothing to resume")
            return None
        run_id = self.state.add_run(project=project, mission=mission, wp=wp, role=parent.role, kind="nudge",
                                    parent_id=parent.id, agent=parent.agent, session_id=parent.session_id,
                                    workspace=parent.workspace, prompt_file=parent.prompt_file, meta=parent.info)
        prompt = NUDGE_PROMPT.format(problem=problem or "your session ended without the required final tag.",
                                     tag=TAGS[parent.role])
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
