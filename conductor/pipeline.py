"""A mission end to end: specify → plan → tasks → analyze → build → accept → merge → mission review → retrospective.

Each phase is done when spec-kitty's own artifact for it exists (the same signals as
`orchestrator-api design-status` for the design phases), so the conductor never keeps its own idea of
where a mission is — with one addition of its own: a design phase whose upstream doc changed after it
last ran (remediation edits) is stale and runs again (`phase_stale`). Each phase runs
spec-kitty's own command in a fresh agent session; `build` is the
WP loop (`scheduler.decide`). `next_phase()` is pure, like `decide()`, and is unit-tested directly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from types import SimpleNamespace

from .frameworks.base import PhaseProgress, PhaseSpec, PipelineConfig

PHASES = ("specify", "plan", "tasks", "analyze", "build", "accept", "merge", "mission-review", "retrospective")
DESIGN = ("specify", "plan", "tasks", "analyze")
CLOSEOUT = ("accept", "merge", "mission-review", "retrospective")
PHASE_ROLES = DESIGN + CLOSEOUT

LABELS = {"specify": "Specify", "plan": "Plan", "tasks": "Tasks", "analyze": "Analyze", "build": "Build",
          "accept": "Accept", "merge": "Merge", "mission-review": "Review", "retrospective": "Retro"}

# What each phase leaves behind (shown on the phase page, used in nudges).
ARTIFACT = {"specify": "spec.md", "plan": "plan.md", "tasks": "tasks.md", "analyze": "analysis-report.md",
            "accept": "meta.json (accepted_by)", "merge": "all WPs done", "mission-review": "mission-review-report.md (or mission-review.md)",
            "retrospective": "retrospective.yaml"}

# The spec-kitty pipeline as a framework-agnostic PipelineConfig. The module-level names above stay as
# spec-kitty's (older code and tests import them); framework-aware code passes `spec=` instead.
SPEC_KITTY_PIPELINE = PipelineConfig(
    framework="spec-kitty",
    phases=tuple(PhaseSpec(p, LABELS[p], "design" if p in DESIGN else "closeout" if p in CLOSEOUT else "build",
                           ARTIFACT.get(p, "all WPs approved"), confirm_marker=p in ("specify", "plan"))
                 for p in PHASES),
    default_pause_after=("specify", "plan", "tasks"),
    default_pause_before=("merge",),
    initial_phase="specify",
    gate_build=False,
)

# The prompt each phase starts with. Slash commands must be the very first thing in the prompt.
COMMAND = {
    "specify": "/spec-kitty.specify {brief}",
    "plan": "/spec-kitty.plan --mission {mission}",
    "tasks": "/spec-kitty.tasks --mission {mission}",
    "analyze": "/spec-kitty.analyze --mission {mission}",
    "accept": "/spec-kitty.accept --mission {mission}",
    "merge": "/spec-kitty.merge --mission {mission}",
    "mission-review": ("Use the spec-kitty-mission-review skill to review the merged mission {mission} "
                       "(it runs `spec-kitty review --mission {mission}`, which writes mission-review-report.md; if that "
                       "command can't run, write your report to kitty-specs/{mission}/mission-review.md). Its dead-code scan only "
                       "understands Python: on a project without Python sources it reports 'undeterminable' and a "
                       "fail verdict; say so in your summary as a tool limitation, not a finding. "
                       "Record follow-ups; do not change code."),
    "retrospective": ("Use the spk-gate-retrospective skill for mission {mission}: author the retrospective with "
                      "`spec-kitty retrospect create --mission {mission}` if it doesn't exist yet (verify it if it "
                      "does), then summarize process issues, recurring blockers and follow-up work, keeping product "
                      "bugs and process improvements separate."),
}

# spec-kitty review's dead-code and BLE001 gates only scan Python: on a project without Python sources it writes
# `verdict: fail` for a gate that could not run. There the skill's own review is the whole review.
MISSION_REVIEW_NO_PYTHON = (
    "Use the spec-kitty-mission-review skill to review the merged mission {mission}, but do not run "
    "`spec-kitty review`: its dead-code and BLE001 gates only scan Python, and this project has no Python "
    "sources, so it would write a fail verdict that is not a finding. Do the skill's review yourself and write "
    "your report to kitty-specs/{mission}/mission-review.md, with your verdict near the top. "
    "Record follow-ups; do not change code.")


def phase_prompt(phase: str, mission: str, brief: str = "", python: bool = True) -> str:
    template = MISSION_REVIEW_NO_PYTHON if phase == "mission-review" and not python else COMMAND[phase]
    return template.format(mission=mission, brief=brief).strip()


_PLACEHOLDER_TITLE = re.compile(r"^#\s.*\[[A-Z][A-Z0-9 _-]{2,}\]", re.M)


def written(path) -> bool:
    """The artifact exists and is more than spec-kitty's blank template (whose title is still a placeholder
    like `# Mission Specification: [MISSION NAME]`): specify and plan scaffold their file before writing it."""
    try:
        head = path.read_text(errors="replace")[:4000]
    except OSError:
        return False
    title = next((ln for ln in head.splitlines() if ln.startswith("# ")), "")
    return not _PLACEHOLDER_TITLE.match(title)


@dataclass
class MissionStatus:
    spec: bool = False
    plan: bool = False
    tasks: bool = False            # finalize-tasks has bootstrapped WP status
    analysis: bool = False
    wps_total: int = 0
    wps_approved: int = 0          # approved or done
    wps_done: int = 0
    accepted: bool = False
    review_report: bool = False
    retrospective: bool = False
    open_decisions: list[dict] = field(default_factory=list)
    # Phases whose artifact exists but whose conductor run didn't confirm completion (`PHASE COMPLETE`).
    # spec.md and plan.md appear early (scaffolds, drafts mid-interview), so the file alone isn't proof.
    unconfirmed: set[str] = field(default_factory=set)
    # mtime of each design artifact (0.0 when missing): a phase whose upstream doc changed after its
    # own artifact was written is stale and must run again (see phase_stale).
    plan_mtime: float = 0.0
    tasks_mtime: float = 0.0
    analysis_mtime: float = 0.0
    # start time of the last *succeeded* conductor run of tasks / analyze (0.0 when there is none):
    # a phase that re-ran is fresh from its own run even when the agent verified and rewrote nothing.
    tasks_run_at: float = 0.0
    analyze_run_at: float = 0.0


def _sk_phase_stale(phase: str, st: MissionStatus) -> bool:
    if phase == "tasks":
        return st.tasks and st.plan_mtime > max(st.tasks_mtime, st.tasks_run_at)
    if phase == "analyze":
        ran = max(st.analysis_mtime, st.analyze_run_at)
        return st.analysis and (st.plan_mtime > ran or st.tasks_mtime > ran)
    return False


def phase_stale(phase: str, st) -> bool:
    """True when a doc upstream of `phase` changed after the phase last ran, so the phase must run
    again: tasks is stale when plan.md is newer than the later of tasks.md and the last succeeded tasks
    run, analyze when plan.md or tasks.md is newer than the later of the analysis report and the last
    succeeded analyze run. Remediation edits ("fix the findings") hit exactly this case — and the
    re-run that follows makes the phase fresh again even when the agent only verifies and changes no
    files, so the comparison never loops. Equal timestamps are fresh; missing files count as 0.0.
    For other frameworks `st` is a PhaseProgress, which carries the framework's own verdict."""
    if isinstance(st, PhaseProgress):
        return bool(st.stale.get(phase))
    return _sk_phase_stale(phase, st)


def _sk_phase_done(phase: str, st: MissionStatus) -> bool:
    merged = st.wps_total > 0 and st.wps_done == st.wps_total
    return {
        "specify": st.spec,
        "plan": st.plan,
        "tasks": st.tasks and not _sk_phase_stale("tasks", st),
        "analyze": st.analysis and not _sk_phase_stale("analyze", st),
        "build": st.wps_total > 0 and st.wps_approved == st.wps_total,
        "accept": st.accepted or merged,
        "merge": merged,
        "mission-review": st.review_report,
        "retrospective": st.retrospective,
    }[phase]


def phase_done(phase: str, st) -> bool:
    if isinstance(st, PhaseProgress):
        return bool(st.done.get(phase))
    return _sk_phase_done(phase, st)


def progress_of(st, spec: PipelineConfig | None = None) -> PhaseProgress:
    """Any mission status as a PhaseProgress (spec-kitty's MissionStatus is converted)."""
    if isinstance(st, PhaseProgress):
        return st
    spec = spec or SPEC_KITTY_PIPELINE
    return PhaseProgress(done={p: _sk_phase_done(p, st) for p in spec.ids},
                         stale={p: _sk_phase_stale(p, st) for p in spec.ids},
                         unconfirmed=set(st.unconfirmed), open_decisions=list(st.open_decisions))


def _spec(spec: PipelineConfig | None) -> PipelineConfig:
    return spec or SPEC_KITTY_PIPELINE


def current_phase(st, spec: PipelineConfig | None = None) -> str | None:
    """The first phase that isn't done; None when the mission is complete."""
    return next((p for p in _spec(spec).ids if not phase_done(p, st)), None)


def effective_gates(gates, spec: PipelineConfig | None = None):
    """The gates that apply to this framework's missions. A list that names none of its phases was written for
    another framework (a conductor.yaml from before OpenSpec lists only spec-kitty's), so the framework's own
    defaults apply; an empty list still means no gates."""
    sp = _spec(spec)
    after, before = list(gates.pause_after), list(gates.pause_before)
    if after and not set(after) & set(sp.ids):
        after = list(sp.default_pause_after)
    if before and not set(before) & set(sp.ids):
        before = list(sp.default_pause_before)
    if (after, before) == (list(gates.pause_after), list(gates.pause_before)):
        return gates
    return SimpleNamespace(pause_after=after, pause_before=before)


def gate_for(phase: str, st, gates, approvals: set[str], spec: PipelineConfig | None = None) -> str | None:
    """The approval the human owes before `phase` may start, if any: 'after:<prev>' or 'before:<phase>'.
    An after-gate only applies to the phase right after it, so missions already past it are not stopped.
    Gates name phases; a gate on a phase this framework doesn't have never applies."""
    ids = _spec(spec).ids
    i = ids.index(phase)
    prev = ids[i - 1] if i else None
    if prev and prev in gates.pause_after and f"after:{prev}" not in approvals:
        return f"after:{prev}"
    if phase in gates.pause_before and f"before:{phase}" not in approvals:
        return f"before:{phase}"
    return None


GATE_LABELS = {"after:specify": "Approve the spec", "after:plan": "Approve the plan",
               "after:tasks": "Approve the tasks", "after:propose": "Approve the proposal",
               "before:merge": "Approve the merge"}


def gate_label(gate: str, spec: PipelineConfig | None = None) -> str:
    when, phase = gate.split(":", 1)
    labels = {**LABELS, **(spec.labels if spec else {})}
    return GATE_LABELS.get(gate, f"Approve {'after' if when == 'after' else 'before'} {labels.get(phase, phase)}")


@dataclass
class PhaseAction:
    kind: str                      # wait | build | dispatch | gate | flag | hold | handoff | resume | complete
    phase: str | None = None
    reason: str = ""
    run_id: int | None = None


CHAT_WAITING = "the agent replied and is waiting for you (see its last message)"
COMPLETE_MARKER = "PHASE COMPLETE"
CONFIRMED = ("specify", "plan")    # phases whose artifact appears before the phase is really finished
LIMIT_RESUME = ("Kitty Conductor: your session was cut off by the usage limit, which has now reset. "
                "Pick up exactly where you stopped; if you were replying to the human, finish that reply.")
HANDOFF_PHASE_NOTE = (
    "Kitty Conductor: {old_agent} was cut off by its usage limit while running {phase}. You are taking over "
    "as fallback. Inspect the workspace and any partial artifacts already written in kitty-specs/{mission}/ "
    "and finish the phase cleanly."
)


def limit_cut(phase: str, run, limited, fallbacks: dict[str, str] | None = None,
              spec: PipelineConfig | None = None) -> PhaseAction | None:
    """A run the usage limit cut off left nothing for the human to answer: hand off to a fallback agent if
    configured and available, else hold while its agent is out of quota and resume its own session on reset."""
    if run is None or not run.hit_limit:
        return None
    label = _spec(spec).labels.get(phase, phase)
    if run.agent in limited:
        fb = (fallbacks or {}).get(run.agent)
        if fb:
            return PhaseAction("handoff", phase, f"{run.agent} hit its usage limit; handing off "
                                                 f"{label} to {fb}", run.id)
        return PhaseAction("hold", phase, f"{run.agent} hit its usage limit; {label} resumes "
                                          "automatically when it resets", run.id)
    return PhaseAction("resume", phase, "usage limit reset: resuming", run.id)


def answer_cut(latest, limited, before: str | None = None,
               fallbacks: dict[str, str] | None = None, spec: PipelineConfig | None = None) -> PhaseAction | None:
    """A design-phase chat the usage limit cut off mid-answer — the human said "fix the findings, then
    build", the agent started and the limit stopped it: the mission must not move past an unfinished
    answer, so it is handed off to a fallback or held while its agent is out of quota and resumed once
    the limit resets. Only chats on phases strictly before `before` (the current phase) count; the current
    phase's own cut run is handled by limit_cut below. A chat that ended normally, a human stop (killed) or
    a non-chat run does not hold anything."""
    sp = _spec(spec)
    ids = sp.ids
    i = ids.index(before) if before in ids else len(ids)
    for ph in sp.design:
        if ids.index(ph) >= i:
            continue
        run = latest.get(ph)
        if run is not None and run.kind == "chat" and run.hit_limit:
            cut = limit_cut(ph, run, limited, fallbacks=fallbacks, spec=sp)
            if cut:
                # say the whole chain, not just the pause: the fix chat first, then analyze (the doc edits
                # make it stale), and only then the build the mission was waiting on
                label = sp.labels.get(ph, ph)
                tail = ("the build continues only after that, with Analyze re-running first if the plan "
                        "or tasks changed") if sp is SPEC_KITTY_PIPELINE else "the build continues only after that"
                if cut.kind == "hold":
                    cut.reason = (f"the {label} fix chat hit {run.agent}'s usage limit mid-answer; it resumes "
                                  f"automatically when the limit resets — {tail}")
                elif cut.kind == "handoff":
                    fb = (fallbacks or {}).get(run.agent)
                    cut.reason = (f"the {label} fix chat hit {run.agent}'s usage limit mid-answer; handing off "
                                  f"to {fb} — {tail}")
                else:
                    cut.reason = f"usage limit reset: resuming the {label} fix chat; {tail}"
            return cut
    return None


def next_phase(st, approvals: set[str], gates, latest: dict, flags: dict,
               limited=frozenset(), fallbacks: dict[str, str] | None = None,
               spec: PipelineConfig | None = None) -> PhaseAction:
    """What the mission needs next. `latest`/`nudges`/`flags` are keyed by phase name; `limited` holds the
    agents out of plan quota right now, and `fallbacks` maps limited agents to ready fallback agents.
    `st` is spec-kitty's MissionStatus or any framework's PhaseProgress; `spec` is the framework's pipeline
    (spec-kitty's when omitted)."""
    sp = _spec(spec)
    pr = progress_of(st, sp)
    gates = effective_gates(gates, sp)
    ids, labels, artifacts = sp.ids, sp.labels, sp.artifacts
    working = next((ph for ph, r in latest.items() if r is not None and r.active), None)
    if working:  # never gate, dispatch or finish while any agent is still working on this mission
        return PhaseAction("wait", working, "agent working")
    phase = current_phase(pr, sp)
    if phase is None:
        return PhaseAction("complete", reason="every phase is done")
    run = latest.get(phase)
    if phase in flags:
        return PhaseAction("wait", phase, flags[phase].get("reason") or "needs you")
    if pr.open_decisions:
        origin = pr.open_decisions[0].get("origin") or phase
        return PhaseAction("flag", origin if origin in sp.phase_roles else phase,
                           f"{len(pr.open_decisions)} open decision(s) need your answer")
    cut = answer_cut(latest, limited, phase, fallbacks=fallbacks, spec=sp)  # an unfinished fix chat on an earlier phase comes first
    if cut:
        return cut
    i = ids.index(phase)
    prev = ids[i - 1] if i else None
    if prev in pr.unconfirmed and prev not in flags:
        # Its artifact is there but the limit cut the run off before it confirmed: finish it, unless approved.
        cut = None if f"after:{prev}" in approvals else limit_cut(prev, latest.get(prev), limited,
                                                                  fallbacks=fallbacks, spec=sp)
        if cut:
            return cut
        if prev not in gates.pause_after:
            return PhaseAction("flag", prev, f"the agent didn't confirm {prev} is complete: read its last message")
    gate = None if phase == "build" and not sp.gate_build else gate_for(phase, pr, gates, approvals, sp)
    if gate:
        return PhaseAction("gate", phase, gate)
    if phase == "build":
        return PhaseAction("build", phase)
    if phase_stale(phase, pr) and (run is None or run.status == "succeeded"):
        # An upstream doc changed after this phase's artifact (remediation edits): run the phase again;
        # the earlier run's outcome and questions are stale. A failed or killed re-run falls through to
        # the flag below, so a failing re-run never loops.
        return PhaseAction("dispatch", phase)
    if run is not None:
        # Our run for this phase ended and the phase isn't done. Phase commands are conversations (the
        # specify interview, analyze findings, accept verdicts): the agent stops to ask, so the human
        # answers on the phase page, or presses Retry. Never auto-nudge a question away.
        if run.status == "killed":
            return PhaseAction("flag", phase, f"run {run.id} was stopped")
        cut = limit_cut(phase, run, limited, fallbacks=fallbacks, spec=sp)
        if cut:
            return cut
        if COMPLETE_MARKER in (run.summary or ""):
            # The agent believes it's done but the framework's artifact isn't there: nothing for the human to
            # answer, the agent wrote something else (or somewhere else). Say so instead of "waiting for you".
            return PhaseAction("flag", phase, f"{run.agent} says {labels[phase]} is complete, but "
                                              f"{artifacts[phase]} is missing: tell it where it must be, or Retry")
        if run.kind == "chat":
            return PhaseAction("flag", phase, CHAT_WAITING)
        return PhaseAction("flag", phase, f"{run.agent} stopped before {artifacts[phase]} was written: read its last "
                                          "message and reply, or Retry")
    return PhaseAction("dispatch", phase)
