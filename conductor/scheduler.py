"""The autopilot loop: reconcile runs, read lanes from spec-kitty, decide, act.

Agents work the native spec-kitty way (see agents.py):

  planned --`agent action implement` + agent--> in_progress --agent: move-task--> for_review
  for_review --`agent action review` + agent--> in_review --agent: move-task--> approved | planned (rework)

The conductor decides who works on what and when, watches the lanes after each run, nudges a session
that ended without handing the WP on, and flags or blocks what needs a human. Its own lane changes
(block, unblock, the for_review fallback) go through `spec-kitty orchestrator-api`.

A project can also be an OpenSpec project, or run both: everything framework-specific is behind
`self.fw(project, mission)` (conductor/frameworks/), which answers the framework the mission belongs to.
OpenSpec work packages run the same loop, with lanes the conductor keeps itself and agents handing them on through `kitty-conductor wp submit|approve|reject|block` (see `wp_command`).

A project with a `check_command` has a test gate between the two (both frameworks): a for_review WP first gets
a check run (the command in its worktree, no agent), and only a passing check starts the review. A failing one
goes back to the implementer's own session with the output while the WP stays for_review; after
`max_check_failures` failures in a row the WP is blocked for the human.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import health, usage
from . import pipeline as pl
from .agents import SERVICE_BIN, Launch, Sandbox, adapter_for, parse_session_id
from .config import Config
from .frameworks import FrameworkError
from .frameworks.openspec import OpenSpecFramework
from .frameworks.spec_kitty import SpecKittyFramework
from .kitty import Kitty, KittyError
from .runner import Runner
from .services import Services
from .state import CHECK, Run, State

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


NOT_BULK_EDIT = "ack:not-bulk-edit"   # approvals entry: the human says this mission is not a bulk edit
BULK_EDIT_FLAG = "Bulk edit?"


def refusal(message: str, limit: int = 600) -> str:
    """spec-kitty's error text for a flag: without Rich's box drawing, whitespace collapsed."""
    text = re.sub(r"[\u2500-\u257f]+", " ", message or "")
    return _one_line(re.sub(r"\s+", " ", text).strip(), limit)


def bulk_edit_reason(message: str, wp: str) -> str | None:
    """The flag for spec-kitty's bulk-edit inference warning, which refuses the claim until someone decides."""
    if "Bulk Edit Inference Warning" not in (message or ""):
        return None
    words = re.findall(r"'([^']+)' \(\d+pt\)", message)
    seen = f" (it matched {', '.join(dict.fromkeys(words))})" if words else ""
    return (f"{BULK_EDIT_FLAG} spec-kitty won't start {wp}: the spec's wording looks like a bulk edit{seen}. "
            "If it isn't one, confirm that below and implementation continues. If it is, set change_mode to "
            "bulk_edit in the mission's meta.json and add its occurrence map.")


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
    # implement | rework | escalate (rework by the escalation agent) | review | submit | verdict | nudge | block
    # | flag | complete | hold | handoff | resume
    # | check (run the project's check command) | check_fix (send a failed check back to the implementer)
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


def check_failures(runs: list[Run]) -> int:
    """Failed checks in a row for one WP (`runs` newest first). The implementer's fix sessions in between don't
    break the series; any other run does (a review, the rework after an Unblock, a reply to your message). A
    passed check ends it; a stopped or lost check counts neither way."""
    n = 0
    for r in runs:
        if r.is_check:
            if r.status == "succeeded":
                break
            n += r.status == "failed"
        elif r.kind != "check_fix":
            break
    return n


def check_fix_prompt(wp: str, command: str, run: Run, lane: str = "for_review") -> str:
    """What the implementer's own session is told when the check gate fails on its hand-off."""
    how = run.error or (f"exit {run.exit_code}" if run.exit_code is not None else "failed")
    output = run.summary or "(no output)"
    fence = "`" * max(3, max((len(m) for m in re.findall(r"`+", output)), default=0) + 1)  # output may hold ```
    return "\n".join([
        f"Kitty Conductor: you handed {wp} on, but the project's check failed ({how}), so no reviewer has seen it.",
        f"The conductor ran `{command}` in your workspace ({run.workspace}). The end of its output:", "",
        fence, output, fence, "",
        "Fix the cause in this workspace, run the check yourself if you can, and commit your fix. "
        f"{wp} stays {lane}: don't move it and don't hand it on again. When your turn ends the conductor runs "
        "the check again and, once it passes, starts the review. If you can't fix it (the check itself is "
        "broken, or the cause is outside this work package), say so in your final message and end your turn."])


def escalation_note(wp: str, reason: str, reviews: list[Path] = ()) -> str:
    """What the escalation agent is told on top of the framework's rework prompt (which has the latest review)."""
    lines = [f"Kitty Conductor: {wp} was escalated to you ({reason}); another agent's attempts kept coming back "
             "from review. Before you change anything, read the feedback of every earlier review cycle and what is "
             "already committed in this workspace (`git log`, `git status`). Keep what is sound, fix everything "
             "the reviewers asked for, and rework the approach where the earlier attempts went wrong. Then hand "
             f"{wp} on for review as usual."]
    if reviews:
        lines += ["", "Earlier review cycles, oldest first:", *[f"- {f}" for f in reviews]]
    return "\n".join(lines)


def decide(snap: Snapshot, latest: dict[str, Run | None], nudges: dict[str, int], flags: dict[str, dict],
           cfg: Config, capacity: dict[str, int], healthy: dict[str, bool], busy_lanes: set[str],
           limited: set[str] = frozenset(), fallbacks: dict[str, str] | None = None,
           implementers: dict[str, str] | None = None, check_limit: int | None = None,
           check_failures: dict[str, int] | None = None) -> list[Action]:
    """Pure decision table for one mission. No I/O, so it is unit-tested directly.

    `check_limit` turns the test gate on (the project has a `check_command`): a for_review WP gets a
    `check` before any review, a failed check goes back to the implementer's own session (`check_fix`, the
    WP stays for_review), and `check_limit` failures in a row (`check_failures`) block the WP.

    `limited` holds the agents that are out of plan quota right now. When a limited agent has an available
    fallback (`cfg.resolve_fallback` or `fallbacks`), new work routes to the fallback and limit-ended runs
    are handed off (`Action "handoff"`). Otherwise a run that ended without a verdict or hand-off is *held*
    (`Action "hold"`) until quota returns. A killed run is never held or handed off — a human stopped it.

    With an escalation (`cfg.escalation_for`), a WP rejected `after` times goes to the escalation agent
    (`Action "escalate"`, then plain `rework` rounds for it) instead of the routed implementer, until
    `max_review_cycles` blocks it as before. Its review then goes to someone other than its implementer."""
    if snap.complete:
        return [Action("complete", reason="all work packages approved")]
    actions: list[Action] = []
    cap = dict(capacity)
    busy = set(busy_lanes)
    limit = cfg.limits.max_review_cycles

    def pick(agent: str, avoid: tuple[str, ...] = ()) -> tuple[str, bool]:
        if agent in limited:
            fb = (fallbacks.get(agent) if fallbacks is not None
                  else cfg.resolve_fallback(agent, limited, healthy, set(avoid)))
            if fb in avoid:  # the precomputed fallback is one to avoid: look further down the chain
                fb = cfg.resolve_fallback(agent, limited, healthy, set(avoid))
            if fb and fb not in avoid and healthy.get(fb, False):
                return fb, True
        return agent, False

    esc = cfg.escalation_for(snap.project)

    def implementer(w: WPInfo, impl: str | None, kind: str) -> tuple[str | None, str, str]:
        """Who implements the WP's next round: (agent, kind, reason); no agent means block it (reason).
        After `esc.after` review rejections (not counting ones an Unblock forgave) the escalation agent
        takes over from the routed implementer; failed checks never count, they don't reach a reviewer."""
        rejections = w.cycles - w.forgiven
        if esc is None or rejections < esc.after:
            return pick(cfg.routing.implement)[0], kind, ""
        agent, _ = pick(esc.to, avoid=(cfg.routing.implement,))  # its fallback, but never back to the one it replaces
        if agent in limited and esc.when_limited == "block":
            return None, kind, f"{rejections} review rejections and {esc.to} (escalation) is at its usage limit"
        prev = impl or cfg.routing.implement
        if prev == agent:
            return agent, "rework", ""  # already escalated: another round for the same agent
        return agent, "escalate", f"{rejections} review rejections while {prev} implemented it"

    def escalated(w: WPInfo) -> bool:
        return esc is not None and w.cycles - w.forgiven >= esc.after

    def other_reviewer(impl: str, strict: bool) -> str | None:
        """Someone other than the WP's own implementer to review it (escalation.reviewer, then the reviewer's
        fallbacks): the first available, else the first one's own available fallback, else (`strict`: an
        escalated WP) the first, which then waits like any busy agent. Not strict, only an available one is
        returned (None otherwise), so a fallback's self-review still goes ahead as before instead of waiting."""
        names = cfg.review_alternatives(impl, esc)
        ready = next((n for n in names if n not in limited and healthy.get(n, False)), None)
        if ready is not None or not names:
            return ready
        fb, is_fb = pick(names[0], avoid=(impl,))
        if is_fb:
            return fb
        return names[0] if strict else None

    for w in sorted(snap.wps, key=lambda w: w.wp_id):
        run = latest.get(w.wp_id)
        if (run and run.active) or w.wp_id in flags:
            continue
        if w.lane_id and w.lane_id in busy:
            continue  # another WP is running in the same lane worktree
        n = nudges.get(w.wp_id, 0)
        over = w.cycles - w.forgiven >= limit
        cut_chat = run is not None and run.kind == "chat" and run.hit_limit
        impl_agent = (implementers or {}).get(w.wp_id)
        if cut_chat and w.lane in ("claimed", "in_progress", "in_review", "blocked"):
            if run.agent in limited:
                avoid = ((impl_agent,) if w.lane == "in_review" and impl_agent
                         else (cfg.routing.implement,) if escalated(w) else ())
                fb, is_fb = pick(run.agent, avoid=avoid)
                if is_fb:
                    if cap.get(fb, 0) > 0:
                        cap[fb] -= 1
                        if w.lane_id:
                            busy.add(w.lane_id)
                        actions.append(Action("handoff", w.wp_id, fb,
                                              reason=f"{run.agent} hit its usage limit; handing off to {fb}",
                                              run_id=run.id))
                    continue
                actions.append(Action("hold", w.wp_id, run.agent))
                continue

        if w.lane == "planned":
            if over:
                actions.append(Action("block", w.wp_id, reason=f"{w.cycles} review rejections (limit {limit})"))
                continue
            if not w.ready:
                continue
            if cut_chat:
                # a chat the limit cut off mid-answer: retry or hand off before implementing past it
                if run.agent in limited:
                    fb, is_fb = pick(run.agent, avoid=(cfg.routing.implement,) if escalated(w) else ())
                    if is_fb:
                        kind, agent = "handoff", fb
                    else:
                        actions.append(Action("hold", w.wp_id, run.agent))
                        continue
                else:
                    kind, agent = "resume", run.agent
            else:
                # A rejected WP comes back as planned; spec-kitty then gives the implementer its fix-mode prompt.
                agent, kind, why = implementer(w, impl_agent, "rework" if w.cycles else "implement")
                if agent is None:
                    actions.append(Action("block", w.wp_id, reason=why))
                    continue
        elif w.lane in ("claimed", "in_progress"):
            if run is None:
                continue  # claimed outside the conductor: leave it alone (dashboard offers Adopt)
            if run.role == "review":  # rejected to in_progress (older flow): rework in place
                if over:
                    actions.append(Action("block", w.wp_id, reason=f"{w.cycles} review rejections (limit {limit})"))
                    continue
                agent, kind, why = implementer(w, impl_agent, "rework")
                if agent is None:
                    actions.append(Action("block", w.wp_id, reason=why))
                    continue
            elif cut_chat:
                kind, agent = "resume", run.agent
            elif run.kind == "chat":
                actions.append(Action("flag", w.wp_id, reason=CHAT_WAITING))
                continue
            else:
                if run.status != "killed" and run.agent in limited:
                    # An escalated WP cut off mid-run never falls back to the implementer it was taken from.
                    fb, is_fb = pick(run.agent, avoid=(cfg.routing.implement,) if escalated(w) else ())
                    if is_fb:
                        kind, agent = "handoff", fb
                    else:
                        actions.append(Action("hold", w.wp_id, run.agent))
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
            if run and run.kind == "check_fix" and run.status == "killed":
                # A human stopped the fix session: don't re-run the check and resume the agent behind their back.
                actions.append(Action("flag", w.wp_id, reason=f"run #{run.id} was stopped ({run.error or 'killed'})"))
                continue
            if run and run.kind == "check_fix" and run.hit_limit and run.agent in limited:
                # The usage limit cut the fix off: re-checking now would only fail again and use up the
                # failure budget; wait for quota, then the check runs again.
                actions.append(Action("hold", w.wp_id, run.agent))
                continue
            if check_limit is not None and not (run and run.is_check and run.status == "succeeded"):
                # The test gate: no reviewer starts until the project's check command passed on this hand-off.
                if not (run and run.is_check and run.status in ("failed", "killed")):
                    if w.lane_id:  # the check runs in the worktree: nothing else may run there meanwhile
                        busy.add(w.lane_id)
                    actions.append(Action("check", w.wp_id))  # first check, or one lost to a restart
                    continue
                if run.status == "killed":
                    actions.append(Action("flag", w.wp_id, reason=f"check run {run.id} was stopped "
                                                                   f"({run.error or 'killed'})"))
                    continue
                fails = (check_failures or {}).get(w.wp_id, 1)
                if fails >= check_limit:
                    actions.append(Action("block", w.wp_id, reason=f"the check failed {fails} times in a row "
                                                                   f"(limit {check_limit})"))
                    continue
                if not impl_agent:
                    actions.append(Action("flag", w.wp_id, reason=f"the check failed (run {run.id}) and there is "
                                                                   "no implementer session to send it back to"))
                    continue
                kind, agent = "check_fix", impl_agent  # the output goes back to the implementer's own session
            else:
                avoid = (run.agent,) if run and run.role == "implement" else (impl_agent,) if impl_agent else ()
                kind = "review"
                agent, _ = pick(cfg.routing.review, avoid=avoid)
                if agent in avoid and agent not in limited:
                    # The reviewer implemented this WP itself (an escalation to the reviewer, or a fallback):
                    # someone else reviews it. An escalated WP waits for that agent (config validation makes
                    # sure there is one); any other WP keeps its self-review, as before, when no one else is
                    # available right now.
                    agent = other_reviewer(agent, escalated(w)) or agent
                if agent in limited and avoid:
                    # Quota exception: the routed reviewer is out of quota and its only available fallback
                    # is the implementer. Let it review its own WP now rather than hold the mission until
                    # the limit clears — a self-review beats a stalled build (route review to a smarter
                    # agent when you can; this is a stall-breaker, not a quality guarantee).
                    fb = (fallbacks.get(cfg.routing.review) if fallbacks is not None
                          else cfg.resolve_fallback(cfg.routing.review, limited, healthy))
                    if fb and fb in avoid and healthy.get(fb, False):
                        agent = fb
        elif w.lane == "in_review":
            if run is None or run.role != "review":
                continue  # someone else is reviewing
            if cut_chat:
                kind, agent = "resume", run.agent
            elif run.kind == "chat":
                actions.append(Action("flag", w.wp_id, reason=CHAT_WAITING))
                continue
            elif run.status != "killed" and run.agent in limited:
                avoid = (impl_agent,) if impl_agent else ()
                fb, is_fb = pick(run.agent, avoid=avoid)
                if not is_fb:
                    # Quota exception, same as for_review: the cut-off review's only available fallback
                    # is the implementer — let it finish its own review instead of holding the mission.
                    fb2 = (fallbacks.get(run.agent) if fallbacks is not None
                           else cfg.resolve_fallback(run.agent, limited, healthy))
                    if fb2 and fb2 in avoid and healthy.get(fb2, False):
                        fb, is_fb = fb2, True
                if is_fb:
                    kind, agent = "handoff", fb
                else:
                    actions.append(Action("hold", w.wp_id, run.agent))
                    continue
            else:
                act = _ended_run_action(w, run, n, cfg.limits.max_nudges)
                if act.kind != "nudge":
                    actions.append(act)
                    continue
                kind, agent = "nudge", run.agent
        elif w.lane == "blocked":
            if cut_chat:
                kind, agent = "resume", run.agent
            else:
                if run is not None and run.kind == "chat":
                    actions.append(Action("flag", w.wp_id, reason=CHAT_WAITING))
                elif run is not None and run.is_check:  # blocked after failed checks, not by an agent
                    actions.append(Action("flag", w.wp_id, reason=f"{w.wp_id} is blocked after check run {run.id} "
                                                                   f"({run.status}): Unblock to hand it back"))
                elif run is not None:  # our agent gave up and moved it to blocked
                    actions.append(Action("flag", w.wp_id, reason=f"{run.agent} moved {w.wp_id} to blocked: "
                                                                   f"{_one_line(run.summary, 300) or 'no reason given'}"))
                continue
        else:
            continue

        if agent in limited and (run is None or run.status != "killed"):
            # The picked agent is out of quota and no eligible alternative exists (no fallback, or the
            # only fallback is unhealthy): say once why the WP waits, instead of skipping it in
            # silence. The dispatch retries itself when the limit clears.
            actions.append(Action("hold", w.wp_id, agent))
            continue
        if not healthy.get(agent, False) or cap.get(agent, 0) <= 0:
            continue
        cap[agent] -= 1
        if w.lane_id:
            busy.add(w.lane_id)
        reason = ""
        if run and kind == "nudge":
            reason = f"your session ended ({run.status}) but {w.wp_id} is still {w.lane}."
        elif run and kind == "handoff":
            reason = f"{run.agent} hit its usage limit; handing off to {agent}"
        elif run and kind == "check_fix":
            reason = f"the check failed (run {run.id}): sending its output back to {agent}"
        elif kind == "escalate":
            reason = why
        actions.append(Action(kind, w.wp_id, agent, reason=reason,
                              run_id=run.id if run and kind in ("nudge", "resume", "handoff", "check_fix") else None))
    return actions


# How long an agent without plan windows (API-key sign-in) counts as limited after a quota error that names
# no reset time; a held run then resumes, and a new quota error starts the wait again.
API_KEY_QUOTA_BACKOFF = 15 * 60


def _until(at: float | None) -> str:
    """A reset time for a health message: the clock time today, with the date on another day."""
    if not at:
        return "reset"
    when = time.localtime(at)
    same_day = time.strftime("%Y%m%d", when) == time.strftime("%Y%m%d", time.localtime())
    return time.strftime("%H:%M" if same_day else "%b %d %H:%M", when)


class Scheduler:
    def __init__(self, cfg: Config, cfg_path: Path, state: State, kitty: Kitty, runner: Runner):
        self.cfg = cfg
        self.cfg_path = cfg_path
        self.state = state
        self.kitty = kitty
        self.runner = runner
        self.services = Services(state, cfg.data_dir)
        self.pipeline_view: dict[tuple[str, str], dict] = {}   # last pipeline decision per mission, for the UI
        self._dry_runs: dict[tuple[str, str], tuple[float, str]] = {}
        self.snapshots: dict[tuple[str, str], Snapshot] = {}
        self.missions: dict[str, list[dict]] = {}
        self._missions_at = 0.0
        self.health: dict[str, health.Health] = {}
        self.spec_kitty_health = health.Health(True, "not checked yet")  # spec-kitty's own install
        self.framework_health: dict[str, health.Health] = {}            # each framework in use: its CLI
        self._sk_checked = 0.0
        # The spec framework backends per project, primary first. spec-kitty's wraps `kitty` itself, so the
        # scheduler's own spec-kitty calls and the backend's see the same object. A project with both
        # .kittify/ and openspec/ has both: each mission then runs on the framework it belongs to.
        self._sk = SpecKittyFramework(kitty)
        self.frameworks: dict[str, list] = {}
        self._mission_fw: dict[tuple[str, str], str] = {}   # (project, mission) -> framework, from the lists
        self._clash_logged: set[tuple[str, str]] = set()
        self._fw_missions: dict[tuple[str, str], list[dict]] = {}  # (project, framework) -> its last good list
        openspec = None
        for p in cfg.projects:
            fws = []
            for name in p.frameworks or [p.framework or "spec-kitty"]:
                if name == "openspec":
                    openspec = openspec or OpenSpecFramework(
                        cfg.openspec, state, cfg.data_dir,
                        {q.name: q.openspec_split_threshold for q in cfg.projects})
                    fws.append(openspec)
                else:
                    fws.append(self._sk)
            self.frameworks[p.name] = fws
        self._heartbeat_at = 0.0
        self.usage: dict[str, usage.Usage] = {}   # Claude plan limits per agent (newest of poll / run logs)
        self._polled: dict[str, usage.Usage] = {}  # by binary: the last `claude -p /usage` reading
        self.limited: set[str] = set()            # agents out of plan quota now: their ended runs are held
        self._limit_held: dict[tuple[str, str, str], str] = {}  # (project, mission, wp) -> agent, logged once
        self._usage_lock = asyncio.Lock()
        self._gates_logged: set[tuple[str, str, str]] = set()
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

    def project_cfg(self, project: str):
        try:
            return self.cfg.project(project)
        except KeyError:
            return None

    def fw(self, project: str, mission: str | None = None):
        """The spec framework backend a mission runs on (spec-kitty for a project the config doesn't list).
        A project with one framework always answers it; a project with both answers the mission's own: the one
        whose list has it, a draft's chosen one, else the one whose mission directory exists, else the primary."""
        fws = self.frameworks.get(project) or [self._sk]
        if len(fws) == 1 or mission is None:
            return fws[0]
        return self._by_name(fws, self.mission_framework(project, mission)) or fws[0]

    @staticmethod
    def _by_name(fws: list, name: str | None):
        return next((f for f in fws if f.name == name), None)

    def mission_framework(self, project: str, mission: str) -> str | None:
        """Which framework a mission of a mixed project belongs to, or None when nothing says."""
        name = self._mission_fw.get((project, mission))
        if name:
            return name
        if mission.startswith("draft-") and mission[6:].isdigit():
            d = self.state.draft(int(mission[6:]))
            if d is not None and d.get("project") == project:
                return d.get("framework")
        cfg = self.project_cfg(project)
        if cfg is not None:
            for f in self.frameworks.get(project, []):
                try:
                    if f.mission_dir(cfg.path, mission).is_dir():
                        return f.name
                except Exception:  # a backend that can't say: try the next one
                    continue
        return None

    def framework_names(self, project: str) -> list[str]:
        return [f.name for f in self.frameworks.get(project) or [self._sk]]

    def spec(self, project: str, mission: str | None = None):
        return self.fw(project, mission).pipeline_spec()

    def is_phase(self, project: str, key: str, mission: str | None = None) -> bool:
        """A phase of the mission's framework; without a mission, a phase of any framework the project runs."""
        if mission is not None:
            return self.fw(project, mission).is_phase(key)
        return any(f.is_phase(key) for f in self.frameworks.get(project) or [self._sk])

    def _phase_busy(self, project: str, active: list[Run] | None = None) -> bool:
        """Phases share the main checkout (and its git commits): one phase run at a time per project. The
        conductor's own merge (an auto phase, not a run) counts too."""
        if any(p == project and getattr(self.spec(project, m).phase(ph), "auto", False)
               for p, m, ph in self.dispatching):
            return True
        runs = self.state.runs(active=True) if active is None else active
        return any(r.project == project and self.is_phase(project, r.role, r.mission) for r in runs)

    def adapter(self, agent: str, project: str | None = None, mission: str | None = None):
        return adapter_for(self.cfg.agents[agent], self.cfg.permissions,
                           self.fw(project, mission) if project is not None else self._sk,
                           network=self.cfg.policy.network_mode == "enabled")

    def _fallbacks(self) -> dict[str, str]:
        healthy = {a: h.ok for a, h in self.health.items()}
        out: dict[str, str] = {}
        for name in self.limited:
            fb = self.cfg.resolve_fallback(name, self.limited, healthy)
            if fb:
                out[name] = fb
        return out

    def _pick_agent(self, primary: str, avoid: set[str] = frozenset()) -> str:
        if primary not in self.limited:
            return primary
        healthy = {a: h.ok for a, h in self.health.items()}
        return self.cfg.resolve_fallback(primary, self.limited, healthy, avoid=avoid) or primary

    def sandbox(self, project: str, mission: str, run_id: int, role: str = "implement",
                key: str | None = None) -> Sandbox:
        scratch = self.cfg.data_dir / "scratch" / str(run_id)
        # Files the human attached to a message for this WP (or phase): readable, never writable.
        uploads = self.cfg.data_dir / "uploads" / project / mission / key if key else None
        extra = [uploads] if uploads and uploads.is_dir() else []
        fw = self.fw(project, mission)
        records = self.reviews_dir / project / mission
        if fw.is_phase(role):  # phases write their mission docs (through the framework) from the project root
            # Close-out phases audit the whole mission, including review cycles the conductor kept outside it.
            closeout = fw.pipeline_spec().closeout
            return Sandbox(read_only=[*extra, *([records] if role in closeout and records.is_dir() else [])],
                           scratch=scratch)
        if fw.name == "openspec":  # tasks.md lives in the worktree; review cycles in the conductor's records
            read = [*extra, *([records] if records.is_dir() else [])]
            if role == "review":
                pending = fw.feedback_file(self.project_path(project), mission, key or "WP").parent
                pending.mkdir(parents=True, exist_ok=True)
                return Sandbox(read_only=read, scratch=scratch, writable=[pending])
            return Sandbox(read_only=read, scratch=scratch)
        return Sandbox(read_only=[*extra, self.kitty.mission_dir(self.project_path(project), mission)],
                       scratch=scratch)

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

    async def _kitty(self, fn, *args, **kwargs):
        """Run a state-changing spec-kitty call, serialized (each one commits to git)."""
        async with self._write_lock:
            return await asyncio.to_thread(fn, *args, **kwargs)

    # ---- reads ---------------------------------------------------------------
    async def refresh_missions(self, force: bool = False, max_age: float = 60) -> None:
        if not force and time.time() - self._missions_at < max_age:
            return
        for p in self.cfg.projects:
            lists = []
            for f in self.frameworks.get(p.name) or [self._sk]:
                key = (p.name, f.name)
                try:
                    self._fw_missions[key] = await asyncio.to_thread(f.missions, p.path)
                except Exception as e:  # keep that framework's last good list (the other one's still shows)
                    log.warning("%s mission list for %s failed: %s", f.name, p.name, e)
                if key in self._fw_missions:
                    lists.append((f.name, self._fw_missions[key]))
            if lists:
                self.missions[p.name] = self._merge_missions(p.name, lists)
        self._missions_at = time.time()

    def _merge_missions(self, project: str, lists: list[tuple[str, list[dict]]]) -> list[dict]:
        """One project's missions from each framework it runs, each tagged with its framework. Names are the
        conductor's keys, so a name both frameworks use keeps the primary framework's mission (logged once)."""
        out: list[dict] = []
        owner: dict[str, str] = {}
        for name, missions in lists:
            for m in missions:
                slug = m["mission_slug"]
                if slug in owner:
                    if owner[slug] != name and (project, slug) not in self._clash_logged:
                        self._clash_logged.add((project, slug))
                        self.state.log(f"{name} has a mission named {slug} too: the conductor follows the "
                                       f"{owner[slug]} one; rename one of them to run both", level="warn",
                                       project=project, mission=slug)
                    continue
                owner[slug] = name
                out.append({**m, "framework": name})
        if len(lists) > 1:
            for (p, slug) in [k for k in self._mission_fw if k[0] == project]:
                if slug not in owner:
                    del self._mission_fw[(p, slug)]
            self._mission_fw.update({(project, slug): name for slug, name in owner.items()})
        return out

    def _load_snapshot(self, project: str, mission: str) -> Snapshot:
        path = self.project_path(project)
        fw = self.fw(project, mission)
        mtime = fw.events_mtime(path, mission)
        try:
            states, summary = fw.mission_state(path, mission)
        except FrameworkError as e:
            return Snapshot(project, mission, [], {}, mtime, error=str(e))
        forgiven = self.state.forgiven(project, mission)
        wps = [WPInfo(wp_id=w.wp_id, lane=w.lane, deps=list(w.deps), title=w.title, cycles=w.cycles,
                      forgiven=forgiven.get(w.wp_id, 0), lane_id=w.lane_id, ready=w.ready) for w in states]
        return Snapshot(project, mission, wps, summary, mtime)

    async def snapshot(self, project: str, mission: str) -> Snapshot:
        key = (project, mission)
        snap = self.snapshots.get(key)
        mtime = self.fw(project, mission).events_mtime(self.project_path(project), mission)
        if snap is None or key in self._stale or snap.events_mtime != mtime or time.time() - snap.fetched_at > 120:
            self._stale.discard(key)
            snap = await asyncio.to_thread(self._load_snapshot, project, mission)
            self.snapshots[key] = snap
        return snap

    async def refresh_health(self) -> None:
        if time.time() - self._sk_checked > 300:  # cheap, but it starts a Python: every 5 minutes is plenty
            self._sk_checked = time.time()
            in_use = self.cfg.frameworks_in_use()
            fh: dict[str, health.Health] = {}
            if "spec-kitty" in in_use:
                self.spec_kitty_health = fh["spec-kitty"] = await asyncio.to_thread(health.check_spec_kitty,
                                                                                    self.cfg.spec_kitty)
            if "openspec" in in_use:
                fh["openspec"] = await asyncio.to_thread(health.check_openspec, self.cfg.openspec)
            self.framework_health = fh
        results = await asyncio.gather(*(asyncio.to_thread(health.check, a) for a in self.cfg.agents.values()))
        # Built locally and published once: the usage task and the tick both call this, and a reader must never
        # see the fresh probe results (limited agent "ok") before the usage overrides are applied.
        hl = dict(zip(self.cfg.agents, results))
        usage_now = dict(self.usage)
        recent = self.state.runs(limit=40)
        for name, acfg in self.cfg.agents.items():
            if acfg.health in health.LOCAL_MODELS:
                continue  # local model: no plan limits
            logs = [(r.id, Path(r.log_path)) for r in recent if r.agent == name and r.log_path][:8]
            from_runs = await asyncio.to_thread(usage.latest, logs)
            polled = self._polled.get((acfg.kind, acfg.binary, acfg.model or "")) or self._polled.get(acfg.binary)
            if polled and polled.source in usage.NO_WINDOW_SOURCES:  # (a failed poll keeps the source)
                # No plan windows to poll, but a run can still be cut off by the key's quota: count the agent
                # limited until the time the error names, or for a while when it names none.
                until = (from_runs.resets_at or from_runs.at + API_KEY_QUOTA_BACKOFF
                         if from_runs and from_runs.status == "rejected" else 0)
                usage_now[name] = (usage.Usage(polled.windows, "rejected", until, from_runs.at, from_runs.run_id,
                                               from_runs.source)
                                   if until > time.time() else polled)
                if until > time.time() and hl[name].ok:
                    hl[name] = health.Health(False, f"usage limit reached until {_until(until)}")
                continue
            if from_runs and from_runs.status == "rejected" and (not polled or from_runs.at >= polled.at):
                u = usage.Usage(polled.windows if polled else from_runs.windows, "rejected",
                                from_runs.resets_at or (polled.resets_at if polled else None),
                                from_runs.at, from_runs.run_id, from_runs.source)
            else:
                u = max((x for x in (from_runs, polled) if x and x.windows), key=lambda x: x.at, default=polled)
            if not u or not u.windows:
                if hl[name].ok:
                    err = (u.error if u else None) or "waiting for the first usage reading"
                    hl[name] = health.Health(False, err)
                if u:
                    usage_now[name] = u
                continue
            if u:
                if polled and polled.error and u is not polled:
                    u.error = polled.error
                usage_now[name] = u
                stale = time.time() - u.at > 3 * max(15, self.cfg.limits.usage_poll_seconds)
                if stale and hl[name].ok:
                    hl[name] = health.Health(False, "waiting for a fresh usage reading")
                    continue
                if u.limited and hl[name].ok:
                    hl[name] = health.Health(False, f"usage limit reached until {_until(u.resets_at)}")
        self.health, self.usage = hl, usage_now
        # Agents out of quota now: their ended runs are held (not flagged) until the window resets.
        self.limited = {name for name, u in self.usage.items() if u is not None and u.limited}
        self._limit_held = {k: a for k, a in self._limit_held.items() if a in self.limited}

    # ---- loop ----------------------------------------------------------------
    async def refresh_usage(self) -> None:
        """Poll usage once per distinct hosted CLI (local-model wrappers skip it)."""
        async with self._usage_lock:
            targets = {(a.kind, a.binary, a.model or "")
                       for a in self.cfg.agents.values() if a.health not in health.LOCAL_MODELS}
            for kind, binary, model in targets:
                key = (kind, binary, model)
                prev = self._polled.get(key)
                u = await asyncio.to_thread(usage.poll, binary, self.cfg.data_dir, kind=kind, model=model or None)
                if not u.windows and u.source not in usage.NO_WINDOW_SOURCES and prev and prev.windows:
                    # keep the last good reading, show the error
                    u = usage.Usage(prev.windows, prev.status, prev.resets_at, prev.at, None, prev.source, u.error)
                elif (u.error and not u.windows and not u.source and prev and not prev.error
                      and prev.source in usage.NO_WINDOW_SOURCES):
                    # a login with no plan windows stays ready through a failed check (the app server timing out)
                    u = usage.Usage([], prev.status, prev.resets_at, prev.at, None, prev.source, u.error)
                self._polled[key] = u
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
            if r and acfg and acfg.health in health.LOCAL_MODELS and r.cost_usd:
                # Claude Code prices tokens as if a Claude model ran them; a local model costs nothing.
                self.state.update_run(rid, cost_usd=None)
                r = self.state.run(rid)
            if r:
                await self._log_ended(r)
        await asyncio.to_thread(self.services.refresh)
        await self.refresh_health()
        drafts = [d for d in self.state.drafts() if not d["adopted_at"] or time.time() - d["adopted_at"] < 6 * 3600]
        await self.refresh_missions(max_age=10 if drafts else 60)  # a new mission's slug appears mid-specify
        await self.deliver_messages()
        for d in drafts:
            await self.draft_step(d)
        keys = [(p, m["mission_slug"]) for p, ms in self.missions.items() for m in ms]
        await asyncio.gather(*(self.snapshot(p, m) for p, m in keys))
        for p, m in keys:
            enabled, _ = self.state.autopilot(p, m)
            if enabled:
                await self.autopilot_step(p, m)
        if time.time() - self._heartbeat_at >= 300:  # proof of life in server.log while the dashboard is quiet
            self._heartbeat_at = time.time()
            missions = sum(len(ms) for ms in self.missions.values())
            active = len(self.state.runs(active=True, limit=500))
            agents = ", ".join(f"{name}:{'ok' if h.ok else h.detail}" for name, h in self.health.items())
            log.info("heartbeat: %d mission(s), %d active run(s), %s", missions, active, agents)
        self.next_tick_at = time.time() + self.cfg.limits.tick_seconds  # shown as the live countdown
        await self.bump()

    async def _log_ended(self, r: Run) -> None:
        """Record where the run left the WP: the lane is the agent's real outcome."""
        fw = self.fw(r.project, r.mission)
        if r.is_check:  # the test gate: its exit code is the outcome; decide() acts on it next tick
            cmd = r.info.get("command") or "the check"
            what = ("passed" if r.status == "succeeded" else
                    f"{r.status} ({r.error})" if r.error else r.status)
            self.state.log(f"check run {r.id} `{cmd}` {what}", level="info" if r.status == "succeeded" else "warn",
                           project=r.project, mission=r.mission, wp=r.wp)
            if r.status in ("succeeded", "failed"):
                await self.history(r.project, r.mission, r.wp, ACTOR,
                                   f"Kitty Conductor check run #{r.id} (`{_one_line(cmd, 200)}`): {what}.")
            self.invalidate(r.project, r.mission)
            return
        if fw.is_phase(r.role):
            cost = f", ${r.cost_usd:.2f}" if r.cost_usd else ""
            what = "replied" if r.kind == "chat" else r.status
            self.state.log(f"{fw.pipeline_spec().labels.get(r.role, r.role)} run {r.id} by {r.agent} {what}{cost}",
                           level="info" if r.status == "succeeded" else "warn",
                           project=r.project, mission=r.mission, wp=r.wp)
            self.invalidate(r.project, r.mission)
            return
        try:
            lane = await asyncio.to_thread(fw.wp_lane, self.project_path(r.project), r.mission, r.wp) or "?"
        except FrameworkError:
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
            if r.kind == "check_fix" and lane == "for_review":
                what = "fix for the failed check done, the check runs again"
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
        """One autopilot step for a mission: whatever phase it is in."""
        view = await self.pipeline(project, mission)
        act: pl.PhaseAction = view["action"]
        if act.kind == "build":
            await self.build_step(project, mission)
        elif act.kind == "dispatch":
            if pl.phase_stale(act.phase, view["status"]):
                why = ("plan.md changed after the tasks were finalized" if act.phase == "tasks"
                       else "plan.md or tasks.md changed since the last analysis report" if act.phase == "analyze"
                       else f"{act.phase}'s inputs changed since it last ran")
                self.state.log(f"{why}: re-running {act.phase}", level="info",
                               project=project, mission=mission, wp=act.phase)
            await self.dispatch_phase(project, mission, act.phase)
        elif act.kind == "flag":
            self.flag(project, mission, act.phase, act.reason)
        elif act.kind == "hold":  # the usage limit cut the phase run off: resumed once the agent has quota
            run = self.state.run(act.run_id)
            if run:
                self._log_hold(project, mission, act.phase, run.agent)
        elif act.kind == "handoff":
            await self.handoff_phase(project, mission, act.phase, act.run_id)
        elif act.kind == "resume":
            await self.resume_after_limit(project, mission, act.phase, act.run_id)
        elif act.kind == "gate":
            key = (project, mission, act.reason)
            if key not in self._gates_logged:
                self._gates_logged.add(key)
                self.state.log(f"waiting for you: {pl.gate_label(act.reason, self.spec(project, mission))}", level="warn",
                               project=project, mission=mission, wp=act.phase)
        elif act.kind == "complete":
            self.state.set_autopilot(project, mission, False, "done")
            last = self.spec(project, mission).ids[-1]
            self.state.log(f"mission done: every phase through {self.spec(project, mission).labels[last].lower()} is "
                           "complete; autopilot off", project=project, mission=mission)

    def _unconfirmed(self, project: str, mission: str, phases) -> set[str]:
        """Phases whose last conductor run didn't confirm completion (no `PHASE COMPLETE`)."""
        return {ph for ph in phases if (r := self.state.current_run(project, mission, ph)) is not None
                and pl.COMPLETE_MARKER not in (r.summary or "")}

    async def mission_status(self, project: str, mission: str):
        """spec-kitty: its MissionStatus; any other framework: the backend's PhaseProgress."""
        fw = self.fw(project, mission)
        path = self.project_path(project)
        if fw.name != "spec-kitty":
            snap = await self.snapshot(project, mission)
            lanes = [] if snap.error else [w.lane for w in snap.wps]
            unconfirmed = self._unconfirmed(project, mission, fw.pipeline_spec().confirmed)
            return await asyncio.to_thread(fw.phase_progress, path, mission, lanes, unconfirmed)
        mdir = self.kitty.mission_dir(path, mission)
        if not mdir.is_dir():
            return pl.MissionStatus()
        snap = await self.snapshot(project, mission)
        lanes = [] if snap.error else [w.lane for w in snap.wps]
        meta = self.kitty.meta(path, mission)
        mt = lambda f: f.stat().st_mtime if f.exists() else 0.0  # noqa: E731 — staleness baseline per artifact
        def ran(ph):  # start of the phase's last succeeded run: a phase that re-ran is fresh from it
            r = self.state.current_run(project, mission, ph)
            return r.started_at if r and r.status == "succeeded" else 0.0
        return pl.MissionStatus(
            spec=pl.written(mdir / "spec.md"), plan=pl.written(mdir / "plan.md"),
            tasks=bool(lanes),  # finalize-tasks bootstraps WP status (design-status' own signal)
            analysis=(mdir / "analysis-report.md").exists(),
            plan_mtime=mt(mdir / "plan.md"), tasks_mtime=mt(mdir / "tasks.md"),
            analysis_mtime=mt(mdir / "analysis-report.md"),
            tasks_run_at=ran("tasks"), analyze_run_at=ran("analyze"),
            wps_total=len(lanes), wps_approved=sum(1 for l in lanes if l in ("approved", "done")),
            wps_done=sum(1 for l in lanes if l == "done"),
            accepted=bool(meta.get("accepted_by")),
            review_report=self.kitty.review_report(path, mission).exists(),
            retrospective=self.kitty.retrospective(path, mission) is not None,
            open_decisions=self.kitty.decisions(path, mission),
            unconfirmed=self._unconfirmed(project, mission, pl.CONFIRMED))

    async def pipeline(self, project: str, mission: str) -> dict:
        """Where the mission is and what it needs next (pure decision in pipeline.next_phase)."""
        st = await self.mission_status(project, mission)
        sp = self.spec(project, mission)
        roles = sp.phase_roles
        latest = {ph: self.state.current_run(project, mission, ph) for ph in roles}
        # A WP run still finishing (e.g. a reviewer writing its summary after `move-task --to approved`) also
        # counts as work in progress: never start accept underneath it.
        wp_busy = next((r for r in self.state.runs(project=project, mission=mission, active=True)
                        if r.role not in roles), None)
        if wp_busy:
            latest["build"] = wp_busy
        flags = self.state.flags(project, mission)
        # A flag on a phase whose artifact has since appeared (and was confirmed) is stale: the question it
        # raised is answered. Unconfirmed phases keep theirs: that flag is about the phase being "done" early.
        for ph in [k for k in flags if k in roles]:
            if pl.phase_done(ph, st) and ph not in st.unconfirmed and not (latest.get(ph) and latest[ph].active):
                self.state.clear_flag(project, mission, ph)
                del flags[ph]
        pflags = {k: v for k, v in flags.items() if k in roles}
        pflags.update({ph: {} for p, m, ph in self.dispatching if (p, m) == (project, mission) and ph in roles})
        approvals = self.state.approvals(project, mission)
        act = pl.next_phase(st, approvals, self.cfg.gates, latest, pflags, self.limited, fallbacks=self._fallbacks(),
                            spec=sp)
        cur = pl.current_phase(st, sp)
        phases = []
        for ph in sp.ids:
            run = latest.get(ph)
            done = pl.phase_done(ph, st)
            state = ("done" if done else
                     "active" if (run and run.active) or (ph == "build" and cur == "build") else
                     "gate" if act.kind == "gate" and act.phase == ph else
                     "waiting" if ph in pflags or (act.kind == "flag" and act.phase == ph) else
                     "pending")
            phases.append({"phase": ph, "label": sp.labels[ph], "state": state, "current": ph == cur,
                           "run": run, "flag": pflags.get(ph), "auto": ph in sp.auto_phases})
        view = {"status": st, "action": act, "phases": phases, "current": cur, "approvals": approvals,
                "gate": act.reason if act.kind == "gate" else None}
        self.pipeline_view[(project, mission)] = view
        return view

    async def merge_dry_run(self, project: str, mission: str, max_age: float = 120) -> str:
        key = (project, mission)
        hit = self._dry_runs.get(key)
        if not hit or time.time() - hit[0] > max_age:
            text = await asyncio.to_thread(self.fw(project, mission).merge_dry_run, self.project_path(project), mission)
            self._dry_runs[key] = hit = (time.time(), text)
        return hit[1]

    async def approve(self, project: str, mission: str, gate: str) -> None:
        self.state.approve(project, mission, gate)
        self.state.log(f"you approved: {pl.gate_label(gate, self.spec(project, mission))}", project=project, mission=mission,
                       wp=gate.split(":", 1)[1])
        await self.bump()

    async def acknowledge_not_bulk_edit(self, project: str, mission: str) -> None:
        """The human confirmed the mission isn't a bulk edit: later claims pass --acknowledge-not-bulk-edit,
        and the WPs spec-kitty refused for it are unflagged so the WP loop picks them up again."""
        self.state.approve(project, mission, NOT_BULK_EDIT)
        for wp, f in self.state.flags(project, mission).items():
            if (f.get("reason") or "").startswith(BULK_EDIT_FLAG):
                self.state.clear_flag(project, mission, wp)
        self.state.log("you confirmed this mission is not a bulk edit (spec-kitty's wording check)",
                       project=project, mission=mission)
        await self.bump()

    async def build_step(self, project: str, mission: str) -> None:
        """The WP loop (implement → review → rework) while the mission is in its build phase."""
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
        implementers = {w.wp_id: impl.agent for w in snap.wps
                        if (impl := next((r for r in self.state.runs(project=project, mission=mission,
                                                                     wp=w.wp_id, limit=20)
                                          if r.role == "implement"), None)) is not None}
        pcfg = self.project_cfg(project)
        check_limit = pcfg.max_check_failures if pcfg and pcfg.check_command else None
        fails = ({w.wp_id: check_failures(self.state.runs(project=project, mission=mission, wp=w.wp_id, limit=50))
                  for w in snap.wps if w.lane == "for_review"} if check_limit else None)
        for act in decide(snap, latest, nudges, flags, self.cfg, capacity, healthy, busy,
                          limited=self.limited, fallbacks=self._fallbacks(), implementers=implementers,
                          check_limit=check_limit, check_failures=fails):
            if act.kind == "hold":  # the agent is out of quota: resume it (and say why) once the limit clears
                self._log_hold(project, mission, act.wp, act.agent)
            elif act.kind != "complete":  # the pipeline moves on to accept instead of stopping
                await self.execute(project, mission, act)

    def _log_hold(self, project: str, mission: str, wp: str, agent: str) -> None:
        """One Activity Log line per paused WP, so a silent wait is explained; repeats after the limit clears."""
        key = (project, mission, wp)
        if key in self._limit_held:
            return
        self._limit_held[key] = agent
        u = self.usage.get(agent)
        until = time.strftime("%H:%M", time.localtime(u.resets_at)) if u and u.resets_at else "shortly"
        self.state.log(f"paused: {agent} is at its usage limit until {until}; {wp} resumes automatically",
                       level="info", project=project, mission=mission, wp=wp)

    # ---- mission phases ------------------------------------------------------
    async def dispatch_phase(self, project: str, mission: str, phase: str, brief: str = "") -> int | None:
        """Run a phase's own framework command in a fresh agent session in the project root. A phase the
        conductor performs itself (OpenSpec's merge) runs here instead; it returns None (see run_auto_phase)."""
        key = (project, mission, phase)
        if key in self.dispatching:
            return None
        fw = self.fw(project, mission)
        if phase in fw.pipeline_spec().auto_phases:
            await self.run_auto_phase(project, mission, phase)
            return None
        # Cheap checks first: autopilot retries this every tick while the agent is busy or unhealthy.
        active = self.state.runs(active=True)
        if self._phase_busy(project, active):
            return None  # phases share the main checkout (and its git commits): one at a time per project
        primary = self.cfg.routing.for_phase(phase)
        agent = self._pick_agent(primary)
        h = self.health.get(agent)
        if (h and not h.ok) or sum(1 for r in active if r.agent == agent) >= self.cfg.agents[agent].max_parallel:
            return None
        self.dispatching.add(key)
        try:
            # Without Python sources the agent skips `spec-kitty review`, so its pytest check doesn't apply.
            python = phase != "mission-review" or await asyncio.to_thread(fw.has_python, self.project_path(project))
            needs_review_cmd = fw.name == "spec-kitty" and phase == "mission-review" and python
            if needs_review_cmd and not self.spec_kitty_health.ok:  # recheck now: Retry after the fix works
                self._sk_checked = time.time()
                self.spec_kitty_health = await asyncio.to_thread(health.check_spec_kitty, self.cfg.spec_kitty)
            if needs_review_cmd and not self.spec_kitty_health.ok:
                # The agent would only hit the same refusal and fall back to a hand-written review.
                self.flag(project, mission, phase, f"spec-kitty: {self.spec_kitty_health.detail}, then Retry")
                return None
            if self._phase_busy(project):
                return None  # another phase started while we were checking
            prompt = fw.phase_prompt(self.project_path(project), mission, phase, brief, python)
            self.state.clear_flag(project, mission, phase)
            if agent != primary:
                label = fw.pipeline_spec().labels.get(phase, phase)
                self.state.log(f"fallback: {primary} at usage limit → dispatching {label} to {agent}",
                               level="info", project=project, mission=mission, wp=phase)
            return self._start_run(project, mission, phase, phase, "primary", agent, self.project_path(project),
                                   prompt, {"phase": phase})
        finally:
            self.dispatching.discard(key)

    async def run_auto_phase(self, project: str, mission: str, phase: str) -> str | None:
        """A phase the conductor performs itself, without an agent: OpenSpec's merge (local `git merge --no-ff`
        of the change branch, worktree and branch removed, never pushed). Refusals become a flag on the phase;
        Retry (or Start) runs it again. Returns what was done, or None."""
        key = (project, mission, phase)
        fw = self.fw(project, mission)
        if key in self.dispatching or phase != "merge" or not hasattr(fw, "merge"):
            return None
        if self._phase_busy(project) or self.state.runs(project=project, mission=mission, active=True):
            return None  # never merge (and remove the worktree) under an agent that is still working
        self.dispatching.add(key)
        try:
            async with self._write_lock:
                text = await asyncio.to_thread(fw.merge, self.project_path(project), mission, ACTOR)
        except FrameworkError as e:
            self.flag(project, mission, phase, f"merge not done ({e.code}): {_one_line(e.message, 600)}")
            return None
        finally:
            self.dispatching.discard(key)
        self.state.clear_flag(project, mission, phase)
        self._dry_runs.pop((project, mission), None)
        self.state.log(text, project=project, mission=mission, wp=phase)
        self.invalidate(project, mission)
        await self.bump()
        return text

    async def resume_after_limit(self, project: str, mission: str, phase: str, run_id: int) -> int | None:
        """Resume, in its own session, a phase run the usage limit cut off, once its agent can work again.
        Same rules as dispatch_phase: one phase run per project, a healthy agent with a free slot."""
        key = (project, mission, phase)
        run = self.state.run(run_id)
        if key in self.dispatching or run is None:
            return None
        acfg = self.cfg.agents.get(run.agent)
        if acfg is None:
            self.flag(project, mission, phase, f"{run.agent} hit its usage limit and is no longer configured: Retry")
            return None
        active = self.state.runs(active=True)
        if self._phase_busy(project, active):
            return None
        h = self.health.get(run.agent)
        if (h and not h.ok) or sum(1 for r in active if r.agent == run.agent) >= acfg.max_parallel:
            return None
        self.dispatching.add(key)
        try:
            return await self.nudge(project, mission, phase, run.id, "usage limit reset: resuming",
                                    kind="chat" if run.kind == "chat" else "nudge", prompt=pl.LIMIT_RESUME)
        finally:
            self.dispatching.discard(key)

    async def handoff_phase(self, project: str, mission: str, phase: str, run_id: int,
                            brief: str = "") -> int | None:
        """Hand off a limit-interrupted phase run to the primary agent's configured fallback."""
        key = (project, mission, phase)
        run = self.state.run(run_id)
        if key in self.dispatching or run is None:
            return None
        target = self._pick_agent(run.agent)
        if target == run.agent or target not in self.cfg.agents:
            return None
        active = self.state.runs(active=True)
        if self._phase_busy(project, active):
            return None
        h = self.health.get(target)
        if (h and not h.ok) or sum(1 for r in active if r.agent == target) >= self.cfg.agents[target].max_parallel:
            return None
        self.dispatching.add(key)
        try:
            fw = self.fw(project, mission)
            python = phase != "mission-review" or await asyncio.to_thread(fw.has_python, self.project_path(project))
            if self._phase_busy(project):
                return None
            prompt = fw.phase_prompt(self.project_path(project), mission, phase, brief, python)
            note = fw.handoff_phase_note(run.agent, phase, mission)
            if run.kind == "chat" and run.info.get("message"):
                note += f"\n\nLatest message from the human that was interrupted (do what they asked):\n{run.info['message']}"
            full_prompt = f"{prompt}\n\n---\n{note}"
            self.state.clear_flag(project, mission, phase)
            new_id = self._start_run(project, mission, phase, phase, "handoff", target, self.project_path(project),
                                     full_prompt, {"phase": phase, "handoff_from": run.id})
            self.state.log(f"fallback: {run.agent} at usage limit → handed off "
                           f"{self.spec(project, mission).labels.get(phase, phase)} to {target} "
                           f"(run #{new_id})", level="info", project=project, mission=mission, wp=phase)
            return new_id
        finally:
            self.dispatching.discard(key)

    async def start_mission(self, project: str, brief: str, framework: str | None = None) -> int:
        """New mission from a brief: the framework's first phase (/spec-kitty.specify, /openspec-propose) under a
        draft key until the framework names it. `framework` picks one in a project that runs both (default: the
        project's primary); naming one the project doesn't run is a ValueError."""
        fws = self.frameworks.get(project) or [self._sk]
        fw = self._by_name(fws, framework) if framework else fws[0]
        if fw is None:
            raise ValueError(f"{project} doesn't run {framework} (it runs {', '.join(f.name for f in fws)})")
        await self.refresh_missions(force=True)
        known = [m["mission_slug"] for m in self.missions.get(project, [])]
        did = self.state.add_draft(project, brief, self.cfg.routing.for_phase(fw.pipeline_spec().initial_phase),
                                   known, framework=fw.name)
        self.state.log(f"new mission (draft {did}): {_one_line(brief, 160)}", project=project, mission=f"draft-{did}")
        await self.draft_step(self.state.drafts(project=project)[0])
        return did

    async def draft_step(self, d: dict) -> None:
        """A new mission is known only by its draft key until spec-kitty creates it. Adopt the new slug once the
        specify run ends (agents sometimes recreate a mission mid-run), and re-adopt if the adopted one vanishes."""
        project, key = d["project"], d["key"]
        fws = self.frameworks.get(project) or [self._sk]
        fw = self._by_name(fws, d.get("framework")) if d.get("framework") else fws[0]
        if fw is None:  # started for a framework the project no longer runs: never redo it on another one
            if (project, key, "framework") not in self._gates_logged:
                self._gates_logged.add((project, key, "framework"))
                self.state.log(f"draft {d['id']} was started for {d['framework']}, which {project} no longer runs "
                               f"(it runs {', '.join(f.name for f in fws)}): left as it is", level="warn",
                               project=project, mission=key)
            return
        first = fw.pipeline_spec().initial_phase
        # Only the draft's own framework's missions: in a project that runs both, a spec-kitty mission someone
        # creates meanwhile is never adopted by an OpenSpec draft (or the other way round).
        current = set(m["mission_slug"] for m in self.missions.get(project, [])
                      if len(fws) == 1 or m.get("framework", "spec-kitty") == fw.name)
        taken = {x["mission"] for x in self.state.drafts(project=project) if x["mission"] and x["id"] != d["id"]}

        def created(slug: str) -> str:
            if fw.name == "spec-kitty":  # through `kitty.meta`, which tests replace
                return self.kitty.meta(self.project_path(project), slug).get("created_at") or ""
            return fw.created_at(self.project_path(project), slug)

        new = [slug for slug in current if slug not in d["known"] and slug not in taken]
        if d["mission"]:  # adopted earlier: still there?
            old = d["mission"]
            if old in current or fw.mission_dir(self.project_path(project), old).is_dir() or not new:
                return
            slug = max(new, key=created)
            self.state.adopt_draft(d["id"], project, slug, rename_from=old)
            for ph in fw.pipeline_spec().phase_roles:
                self.state.clear_flag(project, slug, ph)
            self.state.log(f"mission {old} was recreated as {slug}; following it", project=project, mission=slug)
            await self.bump()
            return
        run = self.state.current_run(project, key, first)
        if run is not None and run.active:
            return
        if new:
            slug = max(new, key=created)
            self.state.adopt_draft(d["id"], project, slug)
            self.state.clear_flag(project, slug, first)
            self.state.set_autopilot(project, slug, True, "running")
            self.state.log(f"{fw.name} created mission {slug} for draft {d['id']}; autopilot on",
                           project=project, mission=slug)
            await self.bump()
            return
        if run is None:
            await self.dispatch_phase(project, key, first, brief=d["brief"])
        elif run.hit_limit:  # the usage limit cut the specify run off: hand off if fallback ready, else hold
            if run.agent in self.limited:
                fb = self._pick_agent(run.agent)
                if fb != run.agent:
                    await self.handoff_phase(project, key, first, run.id, brief=d["brief"])
                else:
                    self._log_hold(project, key, first, run.agent)
            else:
                await self.resume_after_limit(project, key, first, run.id)
        elif first not in self.state.flags(project, key):
            self.flag(project, key, first, pl.CHAT_WAITING if run.kind == "chat" else
                      f"{run.agent} stopped before creating the mission: read its last message and reply")

    async def execute(self, project: str, mission: str, act: Action) -> None:
        if act.kind == "complete":
            self.state.set_autopilot(project, mission, False, "ready_for_accept")
            nxt = "`spec-kitty accept`" if self.fw(project, mission).name == "spec-kitty" else "the merge"
            self.state.log(f"all work packages approved: autopilot off, ready for {nxt}",
                           project=project, mission=mission)
        elif act.kind == "flag":
            self.flag(project, mission, act.wp, act.reason)
        elif act.kind == "block":
            await self.block(project, mission, act.wp, act.reason)
        elif act.kind == "implement":
            await self.implement(project, mission, act.wp, act.agent)
        elif act.kind == "rework":
            await self.implement(project, mission, act.wp, act.agent, kind="rework")
        elif act.kind == "escalate":
            await self.escalate(project, mission, act.wp, act.agent, act.reason)
        elif act.kind == "review":
            await self.review(project, mission, act.wp, act.agent)
        elif act.kind == "submit":
            await self.submit(project, mission, act.wp, act.run_id)
        elif act.kind == "nudge":
            await self.nudge(project, mission, act.wp, act.run_id, act.reason)
        elif act.kind == "handoff":
            await self.handoff_wp(project, mission, act.wp, act.agent, act.run_id)
        elif act.kind == "resume":  # a chat the usage limit cut off: resume it as a chat, now that quota is back
            await self.nudge(project, mission, act.wp, act.run_id, "usage limit reset: resuming", kind="chat",
                             prompt=pl.LIMIT_RESUME)
        elif act.kind == "check":
            await self.run_check(project, mission, act.wp)
        elif act.kind == "check_fix":
            await self.check_fix(project, mission, act.wp, act.run_id)
        self.invalidate(project, mission)

    async def handoff_wp(self, project: str, mission: str, wp: str, target_agent: str,
                         parent_run_id: int | None) -> int | None:
        """Hand off a limit-interrupted WP run (or cut chat) to a fallback agent."""
        parent = self.state.run(parent_run_id) if parent_run_id else self.state.latest_run(project, mission, wp)
        if not parent:
            return await self.implement(project, mission, wp, target_agent)
        if parent.role == "review":
            note = (f"Previous reviewer {parent.agent} was cut off by its usage limit mid-review. Inspect the "
                    "workspace and any prior review cycles and complete the review.")
        else:
            note = (f"Previous implementer {parent.agent} was cut off by its usage limit mid-run. Inspect "
                    "`git status` and `git log` in the workspace and continue from where it left off.")
        if parent.kind == "chat" and parent.info.get("message"):
            note += (f"\n\nLatest message from the human that was interrupted (do what they asked):\n"
                     f"{parent.info['message']}")
        snap = self.snapshots.get((project, mission))
        lane = next((w.lane for w in snap.wps if w.wp_id == wp), None) if snap else None
        if lane == "blocked" and parent.role == "implement":
            try:
                await self._kitty(self.fw(project, mission).resume_blocked, self.project_path(project), mission, wp,
                                  target_agent, self.policy(target_agent), "Kitty Conductor: fallback takeover from blocked")
            except FrameworkError as e:
                self.flag(project, mission, wp, f"could not reopen blocked {wp} for fallback ({e.code}): "
                                                 f"{e.message[:200]}")
                return None
            self.invalidate(project, mission)
        rid = await self._dispatch(project, mission, wp, parent.role, target_agent, "handoff", note)
        if rid is not None:
            self.state.log(f"fallback: {parent.agent} at usage limit → handed off {wp} ({parent.role}) "
                           f"to {target_agent} (run #{rid})", level="info", project=project, mission=mission, wp=wp)
        return rid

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

        runs_list = self.state.runs(project=project, mission=mission, wp=wp, limit=50)
        # A check run (the test gate) has a workspace but no agent session: talk to the agent before it.
        parent = next((r for r in runs_list if r.workspace and not r.is_check), None)
        if not parent:
            return fail("no agent session for this WP yet: dispatch an agent first")
        target = parent
        if parent.agent in self.limited:
            fb = self._pick_agent(parent.agent)
            if fb == parent.agent:
                return  # stays pending until the agent is ready again
            existing = next((r for r in runs_list if r.agent == fb and r.role == parent.role and r.workspace
                             and (r.session_id or (r.log_path and parse_session_id(Path(r.log_path))))), None)
            if existing:
                target = existing
            else:
                target = None
                fb_agent = fb
        else:
            fb_agent = None
            h = self.health.get(parent.agent)
            if h and not h.ok:
                return  # stays pending until the agent is ready again

        sid = None
        if target is not None:
            sid = target.session_id or (parse_session_id(Path(target.log_path)) if target.log_path else None)
            if not sid:
                return fail(f"{target.agent} exited before creating a conversation: Retry or Restart fresh")

        ws = target.workspace if target else parent.workspace
        role = target.role if target else parent.role
        agent_name = target.agent if target else fb_agent
        lane = None
        if role in ("implement", "review"):
            self.invalidate(project, mission)
            snap = await self.snapshot(project, mission)
            lane = next((w.lane for w in snap.wps if w.wp_id == wp), None)
        fw = self.fw(project, mission)
        if lane == "blocked" and role == "implement":
            # spec-kitty allows blocked -> in_progress only; the agent hands on from there when you're done.
            try:
                await self._kitty(fw.resume_blocked, self.project_path(project), mission, wp, agent_name,
                                  self.policy(agent_name), "Kitty Conductor: owner is working with the agent")
            except FrameworkError as e:
                return fail(f"could not reopen the blocked WP ({e.code}): {e.message[:200]}")
            self.invalidate(project, mission)
        self.state.clear_flag(project, mission, wp)
        human = "\n\n".join(m["text"] for m in msgs)
        files = [f for m in msgs for f in (m.get("files") or [])]
        # The prompt names the uploaded files' absolute paths; the human-facing message stays as typed.
        text = human
        if files:
            text += ("\n\n" if text else "") + "Attached files (uploaded by the human; read them at these paths):\n"
            text += "\n".join(f"- {f['path']}" for f in files)
        if target is not None:
            run_id = self.state.add_run(project=project, mission=mission, wp=wp, role=role, kind="chat",
                                        parent_id=target.id, agent=agent_name, session_id=sid,
                                        workspace=ws, prompt_file=target.prompt_file,
                                        meta={**target.info, "message": text})
            ok = self._launch(run_id, self.adapter(agent_name, project, mission).resume(
                role, fw.chat_prompt(text, SERVICE_BIN), Path(ws),
                sid, self.sandbox(project, mission, run_id, role, wp)))
        else:
            # Handing off a chat to a fallback agent that has no prior session on this WP/phase yet.
            prompt_text = fw.chat_prompt(text, SERVICE_BIN)
            if fw.is_phase(role):
                python = role != "mission-review" or await asyncio.to_thread(fw.has_python, self.project_path(project))
                prompt_text = (fw.phase_prompt(self.project_path(project), mission, role, "", python) + "\n\n---\n"
                               + fw.handoff_phase_note(parent.agent, role, mission) + "\n\n" + prompt_text)
            else:
                prompt_text = fw.wp_handoff_note(role, wp, ws, parent.agent) + "\n\n" + prompt_text
            acfg = self.cfg.agents[agent_name]
            new_sid = str(uuid.uuid4()) if acfg.kind == "claude" else None
            run_id = self.state.add_run(project=project, mission=mission, wp=wp, role=role, kind="chat",
                                        parent_id=parent.id, agent=agent_name, session_id=new_sid,
                                        workspace=ws, prompt_file=parent.prompt_file,
                                        meta={**parent.info, "message": text, "handoff_from": parent.id})
            ok = self._launch(run_id, self.adapter(agent_name, project, mission).start(
                role, prompt_text, Path(ws), new_sid, self.sandbox(project, mission, run_id, role, wp)))
        for m in msgs:
            self.state.update_message(m["id"], status="sent" if ok else "failed", run_id=run_id, sent_at=time.time())
        via = f" (fallback for {parent.agent})" if agent_name != parent.agent else ""
        self.state.log(f"you → {agent_name}{via} (run {run_id}): {_one_line(human, 160)}"
                       f"{f' [+{len(files)} file(s)]' if files else ''}",
                       project=project, mission=mission, wp=wp)
        if role in ("implement", "review"):  # the Activity Log belongs to WPs
            await self.history(project, mission, wp, "owner", f"Owner to {agent_name} via the Kitty Conductor "
                                                              f"dashboard (run {run_id}): {_one_line(human, 600)}"
                                                              f"{f' [{len(files)} file(s) attached]' if files else ''}")
        await self.bump()

    # ---- activity log --------------------------------------------------------
    async def history(self, project: str, mission: str, wp: str, agent: str, note: str) -> None:
        """Best effort: a failed Activity Log write is logged, never blocks the loop."""
        note = kitty_safe(note)
        try:
            await self._kitty(self.fw(project, mission).add_history, self.project_path(project), mission, wp, agent, note)
        except (FrameworkError, OSError) as e:
            self.state.log(f"could not write Activity Log: {getattr(e, 'message', e)}"[:300], level="warn",
                           project=project, mission=mission, wp=wp)

    # ---- outcomes ------------------------------------------------------------
    def flag(self, project: str, mission: str, wp: str, reason: str) -> None:
        self.state.set_flag(project, mission, wp, NEEDS_HUMAN, reason)
        self.state.log(f"needs human: {reason}", level="warn", project=project, mission=mission, wp=wp)

    async def block(self, project: str, mission: str, wp: str, reason: str) -> None:
        try:
            await self._kitty(self.fw(project, mission).block, self.project_path(project), mission, wp, ACTOR,
                              f"Kitty Conductor: {reason}")
        except FrameworkError as e:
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
        fw = self.fw(project, mission)
        await self._kitty(fw.resume_blocked, self.project_path(project), mission, wp, agent,
                          self.policy(agent), "Kitty Conductor: unblocked from dashboard")
        self.state.clear_flag(project, mission, wp)
        # Give the WP a fresh review-cycle budget, otherwise autopilot would re-block it at once.
        cycles = fw.review_cycles(self.project_path(project), mission).get(wp, 0)
        self.state.forgive(project, mission, wp, cycles)
        self.state.log(f"unblocked → in_progress, handed to {agent}", project=project, mission=mission, wp=wp)
        await self.history(project, mission, wp, ACTOR, f"Unblocked from the Kitty Conductor dashboard: moved to "
                                                        f"in_progress with a fresh review budget, handed to {agent}.")
        self.invalidate(project, mission)
        return await self._dispatch_locked(project, mission, wp, "implement", agent, "rework", "")

    async def submit(self, project: str, mission: str, wp: str, run_id: int) -> None:
        """Implementer said done: in_progress -> for_review (the framework's own gate applies: spec-kitty's commit
        gate; for OpenSpec ticked tasks, a clean worktree and new commits)."""
        run = self.state.run(run_id)
        try:
            await self._kitty(self.fw(project, mission).submit_for_review, self.project_path(project), mission, wp, run.agent,
                              self.policy(run.agent), f"Implemented by {run.agent} (conductor run #{run.id})")
        except FrameworkError as e:
            if self.state.nudges_since_primary(project, mission, wp) >= self.cfg.limits.max_nudges:
                self.flag(project, mission, wp, f"for_review rejected ({e.code}): {e.message[:300]}")
            else:
                await self.nudge(project, mission, wp, run_id,
                                 f"{self.fw(project, mission).name} refused to move {wp} to for_review: {e.code}: "
                                 f"{e.message[:1500]}")
            return
        self.state.log(f"→ for_review (implemented by {run.agent})", project=project, mission=mission, wp=wp)
        await self.history(project, mission, wp, run.agent,
                           f"Kitty Conductor run #{run.id} ({run.kind}): implementation done, moved to for_review. "
                           f"{_one_line(run.summary)}")

    # ---- the test gate (a project's check_command) ------------------------------
    async def _check_workspace(self, project: str, mission: str, wp: str) -> Path | None:
        """Where the WP's code is: the framework's answer, else the workspace its implementer ran in."""
        try:
            ws = await asyncio.to_thread(self.fw(project, mission).check_workspace, self.project_path(project), mission, wp)
        except (FrameworkError, OSError):
            ws = None
        if ws is None or not Path(ws).is_dir():
            impl = next((r for r in self.state.runs(project=project, mission=mission, wp=wp, limit=50)
                         if r.role == "implement" and r.workspace), None)
            ws = Path(impl.workspace) if impl else None
        return Path(ws) if ws is not None and Path(ws).is_dir() else None

    async def run_check(self, project: str, mission: str, wp: str) -> int | None:
        """Run the project's check command in the WP's worktree as a run of its own (role "check": no agent,
        its output shown live like a transcript). The next tick reads the exit code: a pass starts the review,
        a failure goes back to the implementer (see decide)."""
        pcfg = self.project_cfg(project)
        key = (project, mission, wp)
        if not pcfg or not pcfg.check_command or key in self.dispatching:
            return None
        self.dispatching.add(key)
        try:
            ws = await self._check_workspace(project, mission, wp)
            if ws is None:
                self.flag(project, mission, wp, f"the check can't run: {wp}'s worktree wasn't found")
                return None
            cmd = pcfg.check_command
            run_id = self.state.add_run(project=project, mission=mission, wp=wp, role=CHECK, kind=CHECK,
                                        agent=ACTOR, workspace=str(ws),
                                        meta={"command": cmd, "timeout_min": pcfg.check_timeout_min})
            # CI=1: test runners run once instead of watching, and nothing waits for a terminal.
            launch = Launch(argv=["/bin/sh", "-c", cmd], stdin="", cwd=ws, env={"CI": "1"}, merge_stderr=True,
                            display_prompt=f"$ {cmd}\n\nRun by Kitty Conductor in {ws} before {wp}'s review.\n")
            ok = self._launch(run_id, launch)
            self.state.log(f"check → `{cmd}` (run #{run_id})" if ok else f"check `{cmd}` failed to start",
                           level="info" if ok else "error", project=project, mission=mission, wp=wp)
            if not ok:
                # The conductor's problem, not the implementer's: lost (counts neither way), and the human sees it.
                err = (self.state.run(run_id).error or "")[:300]
                self.state.update_run(run_id, status="lost")
                self.flag(project, mission, wp, f"the check could not start (run {run_id}): {err}")
            return run_id
        finally:
            self.dispatching.discard(key)

    async def check_fix(self, project: str, mission: str, wp: str, check_run_id: int | None) -> int | None:
        """A failed check goes back to the implementer: its own session is resumed with the output. The WP stays
        for_review, so no reviewer starts; when the fix run ends, the check runs again."""
        check = self.state.run(check_run_id) if check_run_id else None
        impl = next((r for r in self.state.runs(project=project, mission=mission, wp=wp, limit=50)
                     if r.role == "implement"), None)
        sid = None
        if impl is not None:
            sid = impl.session_id or (parse_session_id(Path(impl.log_path)) if impl.log_path else None)
        if check is None or impl is None or not impl.workspace or not sid:
            what = f"run {check.id}" if check else "the check"
            self.flag(project, mission, wp, f"the check failed ({what}) and there is no implementer session to "
                                            "send it back to")
            return None
        prompt = check_fix_prompt(wp, check.info.get("command") or "the check", check)
        rid = await self.nudge(project, mission, wp, impl.id, f"the check failed (run {check.id}): fix it",
                               kind="check_fix", prompt=prompt)
        if rid is not None:
            await self.history(project, mission, wp, ACTOR,
                               f"Kitty Conductor: the check failed (run #{check.id}); sent its output back to "
                               f"{impl.agent} (run #{rid}) instead of starting a review.")
        return rid

    # ---- `kitty-conductor wp ...` (OpenSpec work packages) ---------------------
    WP_COMMAND_ROLES = {"submit": ("implement",), "approve": ("review",), "reject": ("review",),
                        "block": ("implement", "review")}

    def feedback_allowed(self, run: Run, path: Path) -> bool:
        """A reviewer's feedback file must be one it was allowed to write: its pending feedback dir or its
        run's scratch dir (the conductor copies the file into its review records)."""
        fw = self.fw(run.project, run.mission)
        roots = [fw.feedback_file(self.project_path(run.project), run.mission, run.wp).parent,
                 self.cfg.data_dir / "scratch" / str(run.id)]
        p = path.resolve()
        return any(p.parent == r.resolve() or r.resolve() in p.parents for r in roots)

    async def wp_command(self, run: Run, action: str, note: str = "", reason: str = "",
                         feedback_file: str = "") -> dict:
        """An agent hands its OpenSpec work package on (`kitty-conductor wp submit|approve|reject|block`). The
        run that asks decides which WP it is, and its role decides what it may do: implementers submit,
        reviewers approve or reject, either may block. Raises FrameworkError when refused."""
        fw = self.fw(run.project, run.mission)
        if fw.name != "openspec":
            raise FrameworkError("NOT_SUPPORTED", "spec-kitty work packages are handed on with spec-kitty's own "
                                                  "commands (move-task), not `kitty-conductor wp`")
        allowed = self.WP_COMMAND_ROLES.get(action)
        if allowed is None:
            raise FrameworkError("UNKNOWN_ACTION", f"unknown action {action!r}")
        if fw.is_phase(run.role) or run.role not in allowed:
            raise FrameworkError("WRONG_ROLE", f"a {run.role} run can't {action} (only {' or '.join(allowed)})")
        path = self.project_path(run.project)
        tag = f"{run.agent} (run {run.id})"
        if action == "reject":
            if not feedback_file:
                raise FrameworkError("NO_FEEDBACK", "pass --feedback-file with your review feedback")
            if not self.feedback_allowed(run, Path(feedback_file)):
                raise FrameworkError("BAD_FEEDBACK_PATH", "write the feedback file where your instructions say: "
                                     f"{fw.feedback_file(path, run.mission, run.wp)}")
        async with self._write_lock:
            if action == "submit":
                result = await asyncio.to_thread(fw.submit_for_review, path, run.mission, run.wp, tag, None,
                                                 _one_line(note, 600))
            elif action == "approve":
                result = await asyncio.to_thread(fw.approve, path, run.mission, run.wp, tag, _one_line(note, 900))
            elif action == "reject":
                result = await asyncio.to_thread(fw.reject, path, run.mission, run.wp, tag, feedback_file,
                                                 _one_line(note, 600))
            else:
                result = await asyncio.to_thread(fw.block, path, run.mission, run.wp, tag,
                                                 _one_line(reason or note, 600) or "no reason given")
        self.state.log(f"{run.agent} ran wp {action}: {run.wp} → {result.get('lane')}", project=run.project,
                       mission=run.mission, wp=run.wp)
        self.invalidate(run.project, run.mission)
        await self.bump()
        return result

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
        sid = str(uuid.uuid4()) if self.cfg.agents[agent].kind == "claude" else None
        run_id = self.state.add_run(project=project, mission=mission, wp=wp, role=role, kind=kind,
                                    parent_id=parent_id, agent=agent, session_id=sid, workspace=str(workspace),
                                    prompt_file=meta.get("prompt_path"), meta=meta)
        ok = self._launch(run_id, self.adapter(agent, project, mission).start(role, prompt, workspace, sid,
                                                                     self.sandbox(project, mission, run_id, role, wp)))
        self.state.log(f"{kind} → {agent} (run #{run_id})" if ok else f"{kind} → {agent}: failed to start",
                       level="info" if ok else "error", project=project, mission=mission, wp=wp)
        return run_id

    def prior_reviews(self, project: str, mission: str, wp: str) -> list[Path]:
        """Earlier review-cycle artifacts for a WP (spec-kitty's, plus ones the conductor wrote before it
        switched to native reviews), oldest first."""
        files = set(self.fw(project, mission).prior_review_files(self.project_path(project), mission, wp))
        files |= set((self.reviews_dir / project / mission).glob(f"{wp}-cycle-*.md"))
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
        fw = self.fw(project, mission)
        if fw.name != "spec-kitty":
            try:
                res = await self._kitty(fw.prepare_action, path, mission, wp, role, agent, note=note)
            except FrameworkError as e:
                self.flag(project, mission, wp, f"{role} of {wp} could not start ({e.code}): {refusal(e.message)}")
                return None
            self.invalidate(project, mission)
            return self._start_run(project, mission, wp, role, kind, agent, Path(res.workspace_path), res.prompt,
                                   res.run_meta())
        ack = NOT_BULK_EDIT in self.state.approvals(project, mission)
        try:
            info = await self._kitty(self.kitty.action, path, mission, wp, role, agent, not_bulk_edit=ack)
        except KittyError as e:
            m = re.search(r"already claimed for \w+ by '([^']+)'", e.message)
            if not m:
                self.flag(project, mission, wp, bulk_edit_reason(e.message, wp)
                          or f"spec-kitty agent action {role} refused: {refusal(e.message)}")
                return None
            # Taking over a claim made under another identity (Adopt, an earlier session): act as that claimant.
            self.state.log(f"{wp} is claimed by '{m.group(1)}': dispatching {agent} under that claim",
                           project=project, mission=mission, wp=wp)
            try:
                info = await self._kitty(self.kitty.action, path, mission, wp, role, m.group(1), not_bulk_edit=ack)
            except KittyError as e2:
                self.flag(project, mission, wp, bulk_edit_reason(e2.message, wp)
                          or f"spec-kitty agent action {role} refused: {refusal(e2.message)}")
                return None
        meta = {k: v for k, v in info.items() if k != "prompt"}
        return self._start_run(project, mission, wp, role, kind, agent, Path(info["workspace_path"]),
                               self._preamble(project, mission, wp, role, info, note), meta)

    async def implement(self, project: str, mission: str, wp: str, agent: str, kind: str = "primary") -> int | None:
        return await self._dispatch(project, mission, wp, "implement", agent, kind)

    async def escalate(self, project: str, mission: str, wp: str, agent: str, reason: str) -> int | None:
        """Hand a repeatedly rejected WP to the escalation agent: a fresh session, spec-kitty's fix-mode prompt
        (OpenSpec's rework prompt) with every earlier review, and a note on why it has the WP now."""
        note = escalation_note(wp, reason, self.prior_reviews(project, mission, wp))
        rid = await self._dispatch(project, mission, wp, "implement", agent, "escalate", note)
        if rid is not None:
            self.state.log(f"escalated to {agent} (run #{rid}): {reason}", project=project, mission=mission, wp=wp)
            await self.history(project, mission, wp, ACTOR, f"Kitty Conductor: {reason}; escalated {wp} to "
                                                            f"{agent} (run #{rid}).")
        return rid

    async def handoff(self, project: str, mission: str, wp: str, agent: str) -> int | None:
        """Hand a WP the implementer is working on to another agent, on the human's say-so: the running agent (if
        any) is stopped, and `agent` starts a fresh session in the same workspace with the work so far and every
        earlier review. A blocked WP is unblocked to it instead. It counts as an escalation, so the new agent's
        work is reviewed by someone else."""
        w = next((x for x in (self.snapshots.get((project, mission)).wps if self.snapshots.get((project, mission))
                              else []) if x.wp_id == wp), None)
        if w is None:
            self.flag(project, mission, wp, f"can't hand off {wp}: not found")
            return None
        if w.lane == "blocked":
            return await self.unblock(project, mission, wp, agent)
        if w.lane not in ("planned", "claimed", "in_progress"):
            self.flag(project, mission, wp, f"can't hand off {wp}: it is {w.lane}, not being implemented")
            return None
        latest = self.state.latest_run(project, mission, wp)
        if latest and latest.active:
            await asyncio.to_thread(self.runner.stop, latest.id, f"handed off to {agent} from the dashboard")
        prev = latest.agent if latest else "the previous agent"
        self.state.clear_flag(project, mission, wp)
        note = (f"Kitty Conductor: {wp} was handed over to you by the human; {prev} had it before. Before you "
                "change anything, read what is already committed in this workspace (`git log`, `git status`)"
                " and the feedback of every earlier review cycle. Keep what is sound and carry on. Then hand "
                f"{wp} on for review as usual.")
        reviews = self.prior_reviews(project, mission, wp)
        if reviews:
            note += "\n\nEarlier review cycles, oldest first:\n" + "\n".join(f"- {f}" for f in reviews)
        rid = await self._dispatch(project, mission, wp, "implement", agent, "escalate", note)
        if rid is not None:
            self.state.log(f"handed off to {agent} (run #{rid}) from {prev}", project=project, mission=mission, wp=wp)
            await self.history(project, mission, wp, ACTOR, f"Handed {wp} from {prev} to {agent} from the "
                                                            f"dashboard (run #{rid}).")
        return rid

    async def adopt(self, project: str, mission: str, wp: str, agent: str) -> int | None:
        """Take over a WP claimed outside the conductor, in its existing workspace."""
        return await self._dispatch(project, mission, wp, "implement", agent, "adopt",
                                    "Someone else started this work package. Inspect `git status` and "
                                    "`git log` first and continue from where they left off.")

    async def review(self, project: str, mission: str, wp: str, agent: str) -> int | None:
        return await self._dispatch(project, mission, wp, "review", agent, "primary")

    async def nudge(self, project: str, mission: str, wp: str, parent_id: int | None, problem: str = "",
                    kind: str = "nudge", prompt: str | None = None) -> int | None:
        """Resume the agent's own session once with a short corrective message (or `prompt`). A resumed chat
        stays kind "chat", so its reply goes to the human, and it does not spend the WP's nudge budget."""
        parent = self.state.run(parent_id) if parent_id else self.state.latest_run(project, mission, wp)
        sid = (parent.session_id or (parse_session_id(Path(parent.log_path)) if parent.log_path else None)) if parent else None
        if not parent or not parent.workspace or not sid:
            self.flag(project, mission, wp, "nothing to resume")
            return None
        run_id = self.state.add_run(project=project, mission=mission, wp=wp, role=parent.role, kind=kind,
                                    parent_id=parent.id, agent=parent.agent, session_id=sid,
                                    workspace=parent.workspace, prompt_file=parent.prompt_file, meta=parent.info)
        fw = self.fw(project, mission)
        if prompt is None and fw.is_phase(parent.role):
            prompt = (f"Kitty Conductor: {problem or 'please continue.'}\nContinue the {parent.role} phase from where you "
                      f"stopped. If you need the human, put your question in your final message and end your turn.")
        elif prompt is None:
            snap = self.snapshots.get((project, mission))
            lane = next((w.lane for w in snap.wps if w.wp_id == wp), "?") if snap else "?"
            prompt = fw.nudge_prompt(wp, lane, problem, parent.role)
        self._launch(run_id, self.adapter(parent.agent, project, mission).resume(parent.role, prompt, Path(parent.workspace),
                                                               sid,
                                                               self.sandbox(project, mission, run_id, parent.role, wp)))
        self.state.log(f"nudged {parent.agent} (run #{run_id}): {problem[:120]}",
                       project=project, mission=mission, wp=wp)
        return run_id

    async def dispatch(self, project: str, mission: str, wp: str, role: str, agent: str) -> int | None:
        """Manual dispatch from the dashboard."""
        if role == "review":
            return await self.review(project, mission, wp, agent)
        return await self.implement(project, mission, wp, agent)
