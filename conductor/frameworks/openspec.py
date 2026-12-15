"""OpenSpec backend (`@fission-ai/openspec` 2.x).

A mission is an OpenSpec change (`openspec/changes/<slug>/`). Its pipeline is

    propose → build → merge → archive

`propose` runs the `openspec-propose` skill in the main checkout; the agent commits the change's documents.
`build` is the conductor's WP loop. OpenSpec has no work packages of its own, so the conductor derives them
from tasks.md (`parse_openspec_tasks`): a small change is one WP, a bigger one gets a WP per `## N.` section,
run one after another. The split is locked in the first time a WP starts, so later edits to tasks.md can't
reshuffle work already in progress. WPs run in one conductor-managed worktree on branch `openspec/<slug>`,
and their lanes live in the conductor's own database (OpenSpec only knows ticked checkboxes).
`merge` is done by the conductor itself, locally (`git merge --no-ff`, never a push), after the human approved
it. `archive` runs `openspec archive` in the main checkout and commits the result.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .base import ActionResult, FrameworkError, PhaseProgress, PhaseSpec, PipelineConfig, WPState
from .spec_kitty import artifact_doc, expand_from

OPENSPEC_PIPELINE = PipelineConfig(
    framework="openspec",
    phases=(
        PhaseSpec("propose", "Propose", "design",
                  "proposal.md, specs/, design.md and tasks.md with `- [ ]` tasks (openspec status: planning complete)",
                  confirm_marker=True),
        PhaseSpec("build", "Build", "build", "all WPs approved"),
        PhaseSpec("merge", "Merge", "closeout", "openspec/<change> merged into the base branch", auto=True),
        PhaseSpec("archive", "Archive", "closeout", "openspec/changes/archive/<date>-<change>/"),
    ),
    default_pause_after=("propose",),
    default_pause_before=("merge",),
    initial_phase="propose",
)

WP_BIN = str(Path(sys.executable).parent / "kitty-conductor") + " wp"
DEFAULT_SPLIT_THRESHOLD = 6
TERMINAL = {"approved", "done", "canceled"}

# Read-only OpenSpec commands every role may run (agents check status and read instructions).
READ_ONLY_OPENSPEC = ["Bash(openspec list*)", "Bash(openspec status*)", "Bash(openspec show*)",
                      "Bash(openspec instructions*)", "Bash(openspec validate*)", "Bash(openspec view*)",
                      "Bash(openspec --version)"]

PHASE_NOTE = (
    "You are running unattended under Kitty Conductor, which drives an OpenSpec change through its phases "
    "(propose, build, merge, archive). This session runs ONE phase: {phase}. Follow the OpenSpec skill or "
    "instructions you were given. The human is not watching live and there is no question UI: when you need "
    "the human (a choice only they can make, a requirement you can't infer), write your questions, each with "
    "its options, as your FINAL message and end your turn. The human answers on the dashboard and this session "
    "is resumed with the answer. Never invent an answer and never start the next phase: the conductor does "
    "that. Never run `openspec archive` unless this phase is archive, and never push to a remote. "
    "{done}"
    "A refused command is not evidence: if you could not check something, say so. "
    "Prefer simple commands: each part of a compound command (;, &&, |) must be on the allowlist, and commands "
    "that write through $VARIABLES are refused. " + "{shell}"
    "Long-running processes die with your session: start dev servers with `{service} start -- <command>`."
)
PHASE_DONE = {
    "propose": ("When `openspec status --change <name> --json` reports isPlanningComplete true and "
                "`openspec validate <name>` passes, commit the change's directory (`git add openspec/changes/<name>` "
                "then `git commit`), and only then end your final message with a line containing only: "
                "PHASE COMPLETE. Never write that line while you are waiting for the human. "),
    "archive": ("When the change is archived and the result is committed, end your final message with a line "
                "containing only: PHASE COMPLETE. "),
}

SYSTEM_NOTE = (
    "You are running unattended under Kitty Conductor, which splits an OpenSpec change into work packages and "
    "hands each to an implementer and then a reviewer. No human is watching and nobody can answer questions, "
    "so never stop to ask. Work only on the tasks of your own work package, in the worktree you were given. "
    "The work package is only handed on when you run the `{wp_bin} ...` command your instructions end with. "
    "If you genuinely cannot proceed, run `{wp_bin} block --reason \"<why>\"` instead of stopping silently. "
    "Never run `openspec archive`, never merge branches, never push. "
    "Prefer simple commands: each part of a compound command (;, &&, |) must be on the allowlist, and "
    "commands that write through $VARIABLES are refused. " + "{shell}"
    "A refused command is not evidence: if you could not check something, say you could not check it, "
    "never report what you guessed the result would be. "
    "Long-running processes (dev servers, previews, benchmarks) die with your session, so never start them "
    "yourself; run `{service} start -- <command>` instead. `{service} logs <id>`, `{service} wait <id>` and "
    "`{service} stop <id>` work too."
)
REVIEW_NOTE = (
    "Review policy: judge the work package against its own tasks and the change's specs and design. Request "
    "changes only when a task or a requirement is not met, or the delivered code is incorrect. Hardening "
    "ideas, rare edge cases outside the tasks and style nits are NOT blocking: approve, and list them as "
    "follow-ups in your approval note. Before requesting changes on a WP that was already reviewed, check "
    "whether earlier cycles' issues were fixed and say so."
)
FINISH = {
    "implement": f"commit your work with the finished tasks ticked in tasks.md, then `{WP_BIN} submit --note \"...\"`",
    "review": (f"`{WP_BIN} approve --note \"...\"`, or write your feedback file and "
               f"`{WP_BIN} reject --feedback-file <file>`"),
}
CHAT_PROMPT = (
    "Message from the human, typed into the Kitty Conductor dashboard:\n\n{message}\n\n"
    "---\nDo what they ask and reply briefly; they read your final message on the dashboard and can answer it. "
    "Start servers and other long-running processes with `{service} start -- <command>` so they stay up while "
    "the human uses them. If they answer a question, continue your work from there. If they confirm the work "
    "is complete, finish as your instructions say (for a work package: `" + WP_BIN + " submit` or "
    "`approve`/`reject`). If you need more from them, end your reply with your question."
)
NUDGE_PROMPT = (
    "Kitty Conductor check: your session ended but {wp} is still in lane '{lane}'. {problem}\n"
    "Finish now: complete any remaining work, then hand the work package on ({finish}). If you cannot proceed, "
    f"run `{WP_BIN} block --reason \"<why>\"`."
)
HANDOFF_PHASE_NOTE = (
    "Kitty Conductor: {old_agent} was cut off by its usage limit while running {phase}. You are taking over "
    "as fallback. Inspect the workspace and any partial documents already written in openspec/changes/{mission}/ "
    "and finish the phase cleanly."
)


# ---- tasks.md -> work packages ---------------------------------------------------------------------------
_CHECKBOX = re.compile(r"^\s*[-*+]\s+\[([^\]]*)\]\s?(.*)$")
_SECTION = re.compile(r"^##\s+(\d+)\.?\s+(.*?)\s*$")
_HEADING2 = re.compile(r"^##\s+(.*?)\s*$")
_TASK_ID = re.compile(r"^(\d+(?:\.\d+)*)\s+(.*)$")
_FOLLOW_UP = re.compile(r"workflow\s+follow[- ]?up", re.I)


@dataclass
class OSTask:
    id: str            # "1.2" when the description starts with one, else its position ("3")
    desc: str
    done: bool
    section: int | None
    line: int          # 1-based line in tasks.md


@dataclass
class OSWorkPackage:
    wp_id: str
    title: str
    sections: list[int]
    tasks: list[OSTask]
    deps: list[str] = field(default_factory=list)

    @property
    def done(self) -> bool:
        return bool(self.tasks) and all(t.done for t in self.tasks)


@dataclass
class OSPlan:
    mode: str                              # single | sections
    wps: list[OSWorkPackage]

    def wp(self, wp_id: str) -> OSWorkPackage | None:
        return next((w for w in self.wps if w.wp_id == wp_id), None)

    def lock(self) -> dict:
        """What is recorded when the first WP starts (see `parse_openspec_tasks(locked=...)`)."""
        return {"mode": self.mode, "sections": [w.sections for w in self.wps]}


def parse_tasks(text: str) -> tuple[list[OSTask], list[tuple[int, str]]]:
    """Checkbox tasks and numbered `## N. Title` sections of tasks.md. A checkbox counts as done exactly when
    OpenSpec counts it (`[x]`, `[X]`, `[ x]`); `[ ]`, `[~]` and anything else is open. Items under a
    `## Workflow follow-up` heading are OpenSpec's own reminders, not implementation tasks."""
    tasks: list[OSTask] = []
    sections: list[tuple[int, str]] = []
    section: int | None = None
    skip = False
    seq = 0
    for n, line in enumerate(text.splitlines(), 1):
        h = _HEADING2.match(line)
        if h and not line.startswith("###"):
            skip = bool(_FOLLOW_UP.search(h.group(1)))
            s = _SECTION.match(line)
            section = int(s.group(1)) if s and not skip else None
            if s and not skip:
                sections.append((section, s.group(2)))
            continue
        m = _CHECKBOX.match(line)
        if not m or skip:
            continue
        seq += 1
        body = m.group(2).strip()
        tid = _TASK_ID.match(body)
        tasks.append(OSTask(id=tid.group(1) if tid else str(seq), desc=body,
                            done=m.group(1).strip().lower() == "x", section=section, line=n))
    return tasks, sections


def parse_openspec_tasks(text: str, threshold: int = DEFAULT_SPLIT_THRESHOLD,
                         locked: dict | None = None) -> OSPlan:
    """Work packages for a change. Fewer than `threshold` tasks, or one section (or none): a single WP01 with
    every task. Otherwise one WP per numbered section, in order, each depending on the one before it.
    `locked` (from `OSPlan.lock()`) keeps an earlier split: tasks of sections added later join the last WP.
    Tasks before the first numbered section belong to WP01."""
    tasks, sections = parse_tasks(text)
    nums = list(dict.fromkeys(n for n, _ in sections if any(t.section == n for t in tasks)))
    titles: dict[int, str] = {}
    for n, title in sections:  # a repeated `## N.` number is one section; its titles are joined
        titles[n] = f"{titles[n]} / {title}" if n in titles else title
    if locked:
        mode = locked.get("mode", "single")
        groups = [list(g) for g in locked.get("sections") or []] if mode == "sections" else []
    else:
        mode = "single" if len(tasks) < threshold or len(nums) <= 1 else "sections"
        groups = [[n] for n in nums] if mode == "sections" else []
    if mode != "sections" or not groups:
        return OSPlan("single", [OSWorkPackage("WP01", "All tasks", nums, tasks)])
    wps: list[OSWorkPackage] = []
    owner: dict[int, int] = {}
    for i, g in enumerate(groups):
        for n in g:
            owner[n] = i
        title = "; ".join(titles.get(n, f"Section {n}") for n in g) or f"Section {i + 1}"
        wps.append(OSWorkPackage(f"WP{i + 1:02d}", title, list(g), [],
                                 deps=[f"WP{i:02d}"] if i else []))
    for t in tasks:
        idx = 0 if t.section is None else owner.get(t.section, len(wps) - 1)
        if t.section is not None and t.section not in owner and t.section not in wps[idx].sections:
            wps[idx].sections.append(t.section)
            owner[t.section] = idx
        wps[idx].tasks.append(t)
    # A WP left without tasks (its section emptied after the split was locked) is skipped: each WP waits on
    # the last earlier one that has work, so an empty one never holds the build up.
    prev = None
    for w in wps:
        w.deps = [prev] if prev else []
        if w.tasks:
            prev = w.wp_id
    return OSPlan("sections", wps)


# ---- OpenSpec CLI JSON --------------------------------------------------------------------------------------
def parse_list_json(data: dict) -> list[dict]:
    """`openspec list --json`: active changes. An entry that only groups nested change directories (it carries
    `nested`) is not a change of its own and is skipped; OpenSpec warns about it too."""
    out = []
    for c in data.get("changes") or []:
        if c.get("nested") or not c.get("name"):
            continue
        out.append({"name": c["name"], "completed_tasks": c.get("completedTasks", 0),
                    "total_tasks": c.get("totalTasks", 0), "status": c.get("status")})
    return out


def parse_status_json(data: dict) -> dict:
    """`openspec status --change X --json`. Raises FrameworkError for its error shape."""
    if "changeName" not in data:
        err = next(iter(data.get("status") or []), {})
        raise FrameworkError(err.get("code") or "STATUS_FAILED", err.get("message") or json.dumps(data)[:500])
    return {"change": data["changeName"], "planning_complete": bool(data.get("isPlanningComplete")),
            "complete": bool(data.get("isComplete")),
            "artifacts": {a.get("id"): a.get("status") for a in data.get("artifacts") or []}}


def parse_apply_json(data: dict) -> dict:
    """`openspec instructions apply --change X --json`: progress, tasks (whose `id` is a sequence number; the
    description carries the "1.1" label) and the instruction text."""
    return {"progress": data.get("progress") or {}, "tasks": data.get("tasks") or [],
            "state": data.get("state"), "instruction": data.get("instruction") or "",
            "context_files": data.get("contextFiles") or {}}


def parse_validate_json(data: dict) -> tuple[bool, list[str]]:
    """`openspec validate X --json`. 2.4 prints `{items, summary}`; older docs show `{results: {changes}}`."""
    items = data.get("items")
    if items is None:
        res = data.get("results") or {}
        items = [*(res.get("changes") or []), *(res.get("specs") or [])]
    issues = []
    for it in items:
        for i in it.get("issues") or []:
            issues.append(f"{it.get('id')}: {i.get('message', i) if isinstance(i, dict) else i}")
    valid = all(it.get("valid") for it in items) if items else False
    return valid, issues


def parse_archive_json(data: dict) -> dict:
    a = data.get("archive") or {}
    return {"change": a.get("change"), "archived_as": a.get("archivedAs"), "path": a.get("path"),
            "specs_updated": a.get("specsUpdated"), "totals": a.get("totals") or {}}


_DATED = re.compile(r"^\d{4}-\d{2}-\d{2}-(.+)$")


class OpenSpecFramework:
    name = "openspec"

    def __init__(self, binary: str = "openspec", state=None, data_dir: Path | None = None,
                 split_threshold: dict[str, int] | int = DEFAULT_SPLIT_THRESHOLD, timeout: int = 120):
        self.binary = binary
        self.state = state
        # absolute: worktree paths go to `git -C <project>`, which would resolve a relative one elsewhere
        self.data_dir = Path(data_dir or ".conductor").resolve()
        self.split_threshold = split_threshold
        self.timeout = timeout
        self._status_cache: dict[tuple[str, str], tuple[float, dict | None]] = {}

    # ---- plumbing -------------------------------------------------------------------------
    def _cli(self, cwd: Path, *args: str, timeout: int | None = None) -> dict:
        try:
            proc = subprocess.run([self.binary, *args], cwd=cwd, capture_output=True, text=True,
                                  timeout=timeout or self.timeout, stdin=subprocess.DEVNULL)
        except FileNotFoundError as e:
            raise FrameworkError("NOT_INSTALLED", f"{self.binary} not found") from e
        except subprocess.TimeoutExpired as e:
            raise FrameworkError("TIMEOUT", f"openspec {' '.join(args[:2])} timed out") from e
        text = proc.stdout.strip()
        start = text.find("{")
        if start < 0:  # an error, an old CLI without --json: callers fall back to reading the change dir
            raise FrameworkError("CLI_FAILED", f"openspec {' '.join(args[:2])} (exit {proc.returncode}): "
                                               f"{(proc.stderr or proc.stdout).strip()[-500:]}")
        try:
            data = json.loads(text[start:])
        except json.JSONDecodeError as e:
            raise FrameworkError("BAD_JSON", f"openspec {' '.join(args[:2])}: {e}: "
                                             f"{(proc.stdout + proc.stderr)[-500:]}") from e
        if proc.returncode and not (isinstance(data, dict) and data.get("status")):
            # A failure without OpenSpec's `{status: [...]}` error shape (which parse_status_json reports).
            raise FrameworkError("CLI_FAILED", f"openspec {' '.join(args[:2])} exited {proc.returncode}: "
                                               f"{(proc.stderr or text).strip()[-500:]}")
        return data

    @staticmethod
    def _git(cwd: Path, *args: str, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess:
        try:
            proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=timeout,
                                  stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise FrameworkError("GIT_FAILED", f"git {' '.join(args[:2])}: {e}") from e
        if check and proc.returncode != 0:
            raise FrameworkError("GIT_FAILED", f"git {' '.join(args)}: {(proc.stderr or proc.stdout).strip()[-800:]}")
        return proc

    def _threshold(self, project: Path) -> int:
        t = self.split_threshold
        return t.get(project.name, DEFAULT_SPLIT_THRESHOLD) if isinstance(t, dict) else int(t)

    def _meta(self, project: Path, mission: str) -> dict:
        return self.state.mission_meta(project.name, mission) if self.state else {}

    def _set_meta(self, project: Path, mission: str, **kv) -> None:
        for k, v in kv.items():
            self.state.set_mission_meta(project.name, mission, k, v)

    # ---- identity & health -----------------------------------------------------------------
    def pipeline_spec(self) -> PipelineConfig:
        return OPENSPEC_PIPELINE

    def check_health(self):
        from ..health import check_openspec
        return check_openspec(self.binary)

    @staticmethod
    def detect(project: Path) -> bool:
        return (project / "openspec").is_dir()

    @staticmethod
    def active_dir(project: Path, mission: str) -> Path:
        return project / "openspec" / "changes" / mission

    @staticmethod
    def archived_dir(project: Path, mission: str) -> Path | None:
        root = project / "openspec" / "changes" / "archive"
        if not root.is_dir():
            return None
        hits = sorted(d for d in root.iterdir() if d.is_dir() and (m := _DATED.match(d.name)) and m.group(1) == mission)
        return hits[-1] if hits else None

    def mission_dir(self, project: Path, mission: str) -> Path:
        active = self.active_dir(project, mission)
        if active.is_dir():
            return active
        return self.archived_dir(project, mission) or active

    def worktree(self, project: Path, mission: str) -> Path:
        return self.data_dir / "worktrees" / project.name / mission

    @staticmethod
    def branch(mission: str) -> str:
        return f"openspec/{mission}"

    def tasks_file(self, project: Path, mission: str) -> Path:
        """The WPs' tasks.md: the worktree's copy while the change is being built (implementers tick it there)."""
        wt = self.worktree(project, mission) / "openspec" / "changes" / mission / "tasks.md"
        return wt if wt.exists() else self.mission_dir(project, mission) / "tasks.md"

    def is_archived(self, project: Path, mission: str) -> bool:
        return not self.active_dir(project, mission).is_dir() and self.archived_dir(project, mission) is not None

    # ---- reads -----------------------------------------------------------------------------
    def missions(self, project: Path) -> list[dict]:
        try:
            data = self._cli(project, "list", "--json")
            if "changes" not in data:
                raise FrameworkError("CLI_FAILED", "openspec list printed no changes list")
            names = [c["name"] for c in parse_list_json(data)]
        except FrameworkError:
            root = project / "openspec" / "changes"
            names = sorted(d.name for d in root.iterdir() if d.is_dir() and d.name != "archive"
                           and (d / ".openspec.yaml").exists()) if root.is_dir() else []
        out = [self._mission_entry(project, n, archived=False) for n in names]
        root = project / "openspec" / "changes" / "archive"
        seen = set(names)
        if root.is_dir():
            for d in sorted(root.iterdir(), reverse=True):
                m = _DATED.match(d.name)
                if d.is_dir() and m and m.group(1) not in seen:
                    seen.add(m.group(1))
                    out.append(self._mission_entry(project, m.group(1), archived=True))
        return out

    def _mission_entry(self, project: Path, name: str, archived: bool) -> dict:
        d = self.mission_dir(project, name)
        title = None
        try:
            head = (d / "proposal.md").read_text(errors="replace")[:2000]
            title = next((ln[2:].strip() for ln in head.splitlines() if ln.startswith("# ")), None)
        except OSError:
            pass
        return {"mission_slug": name, "friendly_name": title, "feature_dir": str(d), "framework": self.name,
                "archived": archived}

    def plan(self, project: Path, mission: str) -> OSPlan:
        f = self.tasks_file(project, mission)
        text = f.read_text(errors="replace") if f.exists() else ""
        meta = self._meta(project, mission)
        locked = json.loads(meta["wp_split"]) if meta.get("wp_split") else None
        return parse_openspec_tasks(text, self._threshold(project), locked)

    def _lanes(self, project: Path, mission: str) -> dict[str, dict]:
        return self.state.wp_lanes(project.name, mission) if self.state else {}

    def mission_state(self, project: Path, mission: str) -> tuple[list[WPState], dict]:
        d = self.mission_dir(project, mission)
        if not d.is_dir():
            raise FrameworkError("NO_CHANGE", f"no OpenSpec change {mission} in {project}")
        plan = self.plan(project, mission)
        archived = self.is_archived(project, mission)
        lanes = self._lanes(project, mission)
        lane_of = {w.wp_id: ("done" if archived else (lanes.get(w.wp_id) or {}).get("lane", "planned"))
                   for w in plan.wps}
        wps = []
        for w in plan.wps:
            if not w.tasks and not archived:
                continue
            lane = lane_of[w.wp_id]
            wps.append(WPState(wp_id=w.wp_id, lane=lane, deps=list(w.deps), title=w.title,
                               cycles=(lanes.get(w.wp_id) or {}).get("cycles", 0), lane_id="change",
                               ready=lane == "planned" and all(lane_of.get(x) in ("approved", "done") for x in w.deps)))
        summary: dict[str, int] = {}
        for w in wps:
            summary[w.lane] = summary.get(w.lane, 0) + 1
        return wps, summary

    def wp_lane(self, project: Path, mission: str, wp: str) -> str | None:
        wps, _ = self.mission_state(project, mission)
        return next((w.lane for w in wps if w.wp_id == wp), None)

    def events_mtime(self, project: Path, mission: str) -> float:
        f = self.tasks_file(project, mission)
        t = f.stat().st_mtime if f.exists() else 0.0
        return max(t, self.state.wp_lanes_mtime(project.name, mission) if self.state else 0.0)

    def wp_detail(self, project: Path, mission: str, wp: str) -> dict:
        plan = self.plan(project, mission)
        w = plan.wp(wp)
        tasks = w.tasks if w else []
        lane = (self._lanes(project, mission).get(wp) or {})
        hist = self.state.wp_history(project.name, mission, wp) if self.state else []
        body = [f"## {w.title}" if w else f"## {wp}", ""]
        body += [f"- [{'x' if t.done else ' '}] {t.desc}" for t in tasks]
        if hist:
            body += ["", "## Activity Log", ""]
            body += [f"- {time.strftime('%Y-%m-%d %H:%M', time.localtime(h['at']))} – {h['actor']} – {h['note']}"
                     for h in hist]
        return {"path": self.tasks_file(project, mission), "frontmatter": {"title": w.title} if w else {},
                "body": "\n".join(body),
                "subtasks": [{"id": t.id, "desc": _TASK_ID.sub(r"\2", t.desc), "status": "done" if t.done else "planned"}
                             for t in tasks],
                "status": {"lane": lane.get("lane", "planned")}}

    def review_cycles(self, project: Path, mission: str) -> dict[str, int]:
        return {wp: v.get("cycles", 0) for wp, v in self._lanes(project, mission).items()}

    def reviews_dir(self, project: Path, mission: str) -> Path:
        return self.data_dir / "reviews" / project.name / mission

    def feedback_file(self, project: Path, mission: str, wp: str) -> Path:
        """Where a reviewer writes its feedback before `kitty-conductor wp reject` (it may write only here)."""
        return self.reviews_dir(project, mission) / "pending" / f"{wp}-feedback.md"

    def prior_review_files(self, project: Path, mission: str, wp: str) -> list[Path]:
        return list(self.reviews_dir(project, mission).glob(f"{wp}-cycle-*.md"))

    def decisions(self, project: Path, mission: str, status: str | None = "open") -> list[dict]:
        return []   # OpenSpec has no decision ledger: questions are the agent's final message

    def meta(self, project: Path, mission: str) -> dict:
        return dict(self._meta(project, mission))

    def created_at(self, project: Path, mission: str) -> str:
        f = self.mission_dir(project, mission) / ".openspec.yaml"
        try:
            return _dt.datetime.fromtimestamp(f.stat().st_mtime).isoformat()
        except OSError:
            return ""

    def has_python(self, project: Path) -> bool:
        return True

    def phase_artifact(self, project: Path, mission: str, phase: str) -> dict | None:
        d = self.mission_dir(project, mission)
        if phase == "propose":
            files = [d / n for n in ("proposal.md", "design.md", "tasks.md") if (d / n).exists()]
            files += sorted((d / "specs").rglob("*.md")) if (d / "specs").is_dir() else []
            if not files:
                return None
            docs = [{**artifact_doc(f), "name": str(f.relative_to(d))} for f in files]
            return {**docs[0], "docs": docs}
        if phase == "archive":
            a = self.archived_dir(project, mission)
            return {"path": str(a), "text": f"Archived to {a}", "md": False, "front": "", "blank": False} if a else None
        return None

    # ---- phase progress ----------------------------------------------------------------------
    def _status(self, project: Path, mission: str) -> dict | None:
        d = self.active_dir(project, mission)
        if not d.is_dir():
            return None
        # every file and its mtime: a deleted or added document changes the key, not only a newer edit
        sig = tuple(sorted((str(f), f.stat().st_mtime) for f in d.rglob("*") if f.is_file()))
        key = (str(project), mission)
        hit = self._status_cache.get(key)
        if hit and hit[0] == sig:
            return hit[1]
        try:
            st = parse_status_json(self._cli(project, "status", "--change", mission, "--json"))
        except FrameworkError:
            st = None
        self._status_cache[key] = (sig, st)
        return st

    def planning_complete(self, project: Path, mission: str) -> bool:
        """The proposal is ready to build: OpenSpec says planning is complete (without the CLI: proposal.md is
        there), and tasks.md has checkbox tasks, without which there would be no work package to build."""
        if self.is_archived(project, mission):
            return True
        d = self.active_dir(project, mission)
        tasks, _ = parse_tasks((d / "tasks.md").read_text(errors="replace")) if (d / "tasks.md").exists() else ([], [])
        if not tasks:
            return False
        st = self._status(project, mission)
        return st["planning_complete"] if st is not None else (d / "proposal.md").exists()

    def phase_progress(self, project: Path, mission: str, lanes: list[str], unconfirmed: set[str]) -> PhaseProgress:
        archived = self.is_archived(project, mission)
        merged = archived or bool(self._meta(project, mission).get("merged_at"))
        propose = self.planning_complete(project, mission) if (archived or self.active_dir(project, mission).is_dir()) else False
        build = merged or (bool(lanes) and all(l in ("approved", "done") for l in lanes))
        return PhaseProgress(done={"propose": propose, "build": build, "merge": merged, "archive": archived},
                             unconfirmed={p for p in unconfirmed if p == "propose" and not archived})

    # ---- worktree --------------------------------------------------------------------------
    def _committed(self, project: Path, mission: str) -> None:
        rel = f"openspec/changes/{mission}"
        tracked = self._git(project, "ls-files", "--", f"{rel}/tasks.md", check=False).stdout.strip()
        dirty = self._git(project, "status", "--porcelain", "--", rel, check=False).stdout.strip()
        if not tracked or dirty:
            raise FrameworkError("CHANGE_NOT_COMMITTED",
                                 f"commit {rel}/ in {project} first: the build runs on a branch made from the "
                                 "committed change")

    def _share_deps(self, project: Path, wt: Path) -> None:
        """A fresh worktree has no installed dependencies (node_modules is untracked), so agents couldn't run the
        tests. Hard-link the project's own copy in: instant, no extra disk, and a real directory inside the worktree
        (a symlink would point outside the folders a run may read, and `node_modules/` in .gitignore skips only
        directories). Existing files are never replaced; the worktree's own caches stay its own. Best effort."""
        src, dst = project / "node_modules", wt / "node_modules"
        if not (src / ".package-lock.json").exists() or (dst / ".package-lock.json").exists():
            return
        dst.mkdir(exist_ok=True)
        for cmd in (["cp", "-a", "-l", "-n"], ["cp", "-a", "-n"]):  # hard links, else (other filesystem) a copy
            try:
                if subprocess.run([*cmd, f"{src}/.", str(dst)], capture_output=True, timeout=600,
                                  stdin=subprocess.DEVNULL).returncode == 0:
                    return
            except (OSError, subprocess.TimeoutExpired):
                pass

    def ensure_worktree(self, project: Path, mission: str) -> Path:
        wt = self.worktree(project, mission)
        if (wt / ".git").exists():
            self._share_deps(project, wt)
            return wt
        self._committed(project, mission)
        meta = self._meta(project, mission)
        base = meta.get("base_branch") or self._git(project, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if base == "HEAD":
            raise FrameworkError("DETACHED_HEAD", f"{project} is on a detached HEAD: check out the branch to build on")
        wt.parent.mkdir(parents=True, exist_ok=True)
        self._git(project, "worktree", "prune", check=False)
        exists = self._git(project, "rev-parse", "--verify", "--quiet", f"refs/heads/{self.branch(mission)}",
                           check=False).returncode == 0
        if exists:
            self._git(project, "worktree", "add", str(wt), self.branch(mission))
        else:
            self._git(project, "worktree", "add", "-b", self.branch(mission), str(wt), base)
        self._set_meta(project, mission, base_branch=base, worktree=str(wt), branch=self.branch(mission))
        self._share_deps(project, wt)
        return wt

    # ---- WP transitions ----------------------------------------------------------------------
    def _lane(self, project: Path, mission: str, wp: str) -> dict:
        return self._lanes(project, mission).get(wp) or {"lane": "planned", "cycles": 0}

    def _move(self, project: Path, mission: str, wp: str, to: str, actor: str, note: str = "",
              cycles: int | None = None) -> None:
        self.state.set_wp_lane(project.name, mission, wp, to, cycles)
        self.state.add_wp_history(project.name, mission, wp, actor, f"→ {to}" + (f": {note}" if note else ""))

    def _expect(self, project: Path, mission: str, wp: str, lanes: tuple[str, ...], what: str) -> dict:
        cur = self._lane(project, mission, wp)
        if cur["lane"] not in lanes:
            raise FrameworkError("WRONG_LANE", f"{wp} is {cur['lane']}: {what} needs it {' or '.join(lanes)}")
        return cur

    def prepare_action(self, project: Path, mission: str, wp: str, role: str, agent: str, *,
                       note: str = "", **_ignored) -> ActionResult:
        plan = self.plan(project, mission)
        w = plan.wp(wp)
        if w is None:
            raise FrameworkError("NO_WP", f"{wp} is not a work package of {mission}")
        if role == "implement":
            self._expect(project, mission, wp, ("planned", "in_progress"), "implementing")
        else:
            self._expect(project, mission, wp, ("for_review", "in_review"), "reviewing")
        wt = self.ensure_worktree(project, mission)
        meta = self._meta(project, mission)
        if not meta.get("wp_split"):  # lock the split: later tasks.md edits can't move work between WPs
            self._set_meta(project, mission, wp_split=json.dumps(plan.lock()))
        cur = self._lane(project, mission, wp)
        if role == "implement" and (cur["lane"] == "planned" or not meta.get(f"wp_base:{wp}")):
            self._mark_attempt(project, mission, wp, wt)
        base = self._meta(project, mission).get(f"wp_base:{wp}") or ""
        if role == "implement" and cur["lane"] == "planned":
            self._move(project, mission, wp, "in_progress", agent)
        elif role == "review" and cur["lane"] == "for_review":
            self._move(project, mission, wp, "in_review", agent)
        try:
            apply = parse_apply_json(self._cli(wt, "instructions", "apply", "--change", mission, "--json", timeout=30))
        except FrameworkError:
            apply = {"instruction": "", "context_files": {}}
        prompt = (self._implement_prompt(project, mission, plan, w, wt, cur.get("cycles", 0), apply)
                  if role == "implement" else self._review_prompt(project, mission, w, wt, base))
        if note:
            prompt += "\n\n" + note
        return ActionResult(workspace_path=str(wt), prompt=prompt, fix_mode=role == "implement" and cur.get("cycles", 0) > 0,
                            meta={"branch": self.branch(mission), "base": base})

    def _mark_attempt(self, project: Path, mission: str, wp: str, wt: Path) -> None:
        """wp_base: where the WP began (the reviewer's diff); wp_start: where this attempt began (submit needs a
        new commit since then, so a rework round or an unblocked WP can't be resubmitted unchanged)."""
        head = self._git(wt, "rev-parse", "HEAD").stdout.strip()
        marks = {f"wp_start:{wp}": head}
        if not self._meta(project, mission).get(f"wp_base:{wp}"):
            marks[f"wp_base:{wp}"] = head
        self._set_meta(project, mission, **marks)

    def _docs(self, wt: Path, mission: str) -> list[str]:
        d = wt / "openspec" / "changes" / mission
        files = [d / n for n in ("proposal.md", "design.md", "tasks.md") if (d / n).exists()]
        files += sorted((d / "specs").rglob("*.md")) if (d / "specs").is_dir() else []
        return [f"- {f}" for f in files]

    def _implement_prompt(self, project: Path, mission: str, plan: OSPlan, w: OSWorkPackage, wt: Path, cycles: int,
                          apply: dict) -> str:
        others = [x.wp_id for x in plan.wps if x.wp_id != w.wp_id]
        lines = [f"# Kitty Conductor: implement {w.wp_id} – {w.title}", "",
                 f"You are implementing work package {w.wp_id} of the OpenSpec change `{mission}`, in its worktree "
                 f"{wt} (branch `{self.branch(mission)}`). Work only there.", "",
                 "## Change documents (read them first)", *self._docs(wt, mission), "",
                 f"## Your tasks ({len(w.tasks)})", *[f"- [{'x' if t.done else ' '}] {t.desc}" for t in w.tasks]]
        if others:
            lines += ["", f"Only these tasks are yours. The other tasks belong to {', '.join(others)}, which other runs "
                          "do. Leave their checkboxes alone."]
        lines += ["", "## How to work",
                  "Work through your tasks the way the openspec-apply-change skill does: implement each task, keep "
                  "the change minimal and focused, then tick its checkbox in tasks.md (`- [ ]` → `- [x]`) right away. "
                  "Commit your work in the worktree as you go (`git add` the files, then `git commit`). Never push, "
                  "never run `openspec archive`, never merge."]
        if apply.get("instruction"):
            lines += ["", "OpenSpec's own apply instruction for this change (it covers the whole change; you do "
                          "only your tasks):", "", apply["instruction"].strip()]
        if cycles:
            fb = self.latest_feedback(project, mission, w.wp_id)
            lines += ["", f"## Rework (review cycle {cycles})",
                      "The reviewer requested changes. Address every point below, commit, and hand the work "
                      "package on again."]
            if fb:
                lines += ["", f"Feedback ({fb}):", "", fb.read_text(errors="replace").strip()]
        lines += ["", "## Finish",
                  f"When every task above is ticked and committed and `git -C {wt} status` is clean, run "
                  f"`{WP_BIN} submit --note \"<one line on what you did>\"`. The conductor checks that your tasks "
                  "are ticked, the worktree is clean and there are new commits, and tells you what is missing. "
                  f"If you genuinely cannot proceed, run `{WP_BIN} block --reason \"<why>\"`."]
        return "\n".join(lines)

    def _review_prompt(self, project: Path, mission: str, w: OSWorkPackage, wt: Path, base: str) -> str:
        fb = self.feedback_file(project, mission, w.wp_id)
        fb.parent.mkdir(parents=True, exist_ok=True)
        prior = sorted(self.prior_review_files(project, mission, w.wp_id), key=lambda f: f.stat().st_mtime)
        rng = f"{base}..HEAD" if base else "HEAD~1..HEAD"
        lines = [f"# Kitty Conductor: review {w.wp_id} – {w.title}", "",
                 f"Review the implementation of work package {w.wp_id} of the OpenSpec change `{mission}`, in "
                 f"its worktree {wt} (branch `{self.branch(mission)}`). Do not change code.", "",
                 "## Change documents", *self._docs(wt, mission), "",
                 "## The work package's tasks", *[f"- [{'x' if t.done else ' '}] {t.desc}" for t in w.tasks], "",
                 "## What to review",
                 f"- `git -C {wt} log --oneline {rng}`",
                 f"- `git -C {wt} diff {rng}`",
                 "Check each task against the diff, the specs and the design; run the project's tests where "
                 "they exist."]
        if prior:
            lines += ["", "Earlier review cycles for this WP (read them; say which issues are fixed, and do not "
                          "re-open settled points):", *[f"- {f}" for f in prior]]
        lines += ["", "## Verdict",
                  f"- Approve: `{WP_BIN} approve --note \"<summary, follow-ups>\"`",
                  f"- Changes requested: write your feedback with the Write tool to {fb} (what is wrong, where, "
                  f"and what done looks like), then run `{WP_BIN} reject --feedback-file {fb}`.",
                  f"If you genuinely cannot review, run `{WP_BIN} block --reason \"<why>\"`."]
        return "\n".join(lines)

    def latest_feedback(self, project: Path, mission: str, wp: str) -> Path | None:
        files = sorted(self.prior_review_files(project, mission, wp), key=lambda f: f.stat().st_mtime)
        return files[-1] if files else None

    def submit_for_review(self, project: Path, mission: str, wp: str, actor: str, policy: dict | None = None,
                          note: str = ""):
        """in_progress → for_review, once the WP's tasks are ticked, the worktree is clean and it has commits."""
        self._expect(project, mission, wp, ("in_progress",), "submitting")
        wt = self.worktree(project, mission)
        if not (wt / ".git").exists():
            raise FrameworkError("NO_WORKTREE", f"the worktree {wt} is missing")
        dirty = self._git(wt, "status", "--porcelain").stdout.strip()
        if dirty:
            raise FrameworkError("DIRTY_WORKTREE", "commit or remove these changes first:\n" + dirty[:1500])
        w = self.plan(project, mission).wp(wp)
        open_tasks = [t.desc for t in (w.tasks if w else []) if not t.done]
        if open_tasks:
            raise FrameworkError("TASKS_OPEN", "tick (and commit) these tasks in tasks.md first, or block the WP: "
                                 + "; ".join(open_tasks[:20]))
        meta = self._meta(project, mission)
        start = meta.get(f"wp_start:{wp}") or meta.get(f"wp_base:{wp}")
        if start:
            n = int(self._git(wt, "rev-list", "--count", f"{start}..HEAD").stdout.strip() or 0)
            if n == 0:
                raise FrameworkError("NO_COMMITS", f"no new commits on {self.branch(mission)} since {wp} was "
                                     "picked up")
        self._move(project, mission, wp, "for_review", actor, note)
        return {"lane": "for_review"}

    def approve(self, project: Path, mission: str, wp: str, actor: str, note: str = ""):
        self._expect(project, mission, wp, ("in_review",), "approving")
        self._move(project, mission, wp, "approved", actor, note)
        return {"lane": "approved"}

    def reject(self, project: Path, mission: str, wp: str, actor: str, feedback_file: str | Path, note: str = ""):
        """in_review → planned (rework), recording the feedback as review cycle N."""
        cur = self._expect(project, mission, wp, ("in_review",), "rejecting")
        f = Path(feedback_file)
        try:
            text = f.read_text(errors="replace").strip()
        except OSError:
            text = ""
        if not text:
            raise FrameworkError("NO_FEEDBACK", f"write your feedback to {f} first (it is missing or empty)")
        n = cur.get("cycles", 0) + 1
        dest = self.reviews_dir(project, mission) / f"{wp}-cycle-{n}.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(f"# {wp} review cycle {n}: changes requested by {actor}\n\n{text}\n")
        if f.resolve() == self.feedback_file(project, mission, wp).resolve():
            f.unlink(missing_ok=True)
        self._move(project, mission, wp, "planned", actor, note or f"changes requested (cycle {n})", cycles=n)
        return {"lane": "planned", "cycle": n, "feedback": str(dest)}

    def block(self, project: Path, mission: str, wp: str, actor: str, reason: str):
        cur = self._lane(project, mission, wp)
        if cur["lane"] in TERMINAL:
            raise FrameworkError("WRONG_LANE", f"{wp} is {cur['lane']}")
        self._move(project, mission, wp, "blocked", actor, reason)
        return {"lane": "blocked"}

    # spec-kitty's orchestrator-api `transition` (blocked/planned/canceled): what the scheduler uses to block.
    def transition(self, project: Path, mission: str, wp: str, to: str, actor: str, note: str | None = None):
        if to == "blocked":
            return self.block(project, mission, wp, actor, note or "")
        self._move(project, mission, wp, to, actor, note or "")
        return {"lane": to}

    def resume_blocked(self, project: Path, mission: str, wp: str, actor: str, policy: dict | None = None,
                       note: str = ""):
        self._expect(project, mission, wp, ("blocked",), "resuming")
        try:
            self._mark_attempt(project, mission, wp, self.ensure_worktree(project, mission))
        except FrameworkError:
            pass  # no worktree yet (blocked before it started): the implement run creates it
        self._move(project, mission, wp, "in_progress", actor, note)
        return {"lane": "in_progress"}

    def add_history(self, project: Path, mission: str, wp: str, agent: str, note: str) -> None:
        self.state.add_wp_history(project.name, mission, wp, agent, note)

    def check_workspace(self, project: Path, mission: str, wp: str) -> Path | None:
        """The change's worktree (every WP of a change is built there), where the check gate runs."""
        wt = self.worktree(project, mission)
        if not (wt / ".git").exists():
            return None
        self._share_deps(project, wt)
        return wt

    # ---- merge -------------------------------------------------------------------------------
    @staticmethod
    def merge_preview_label() -> str:
        return "git merge-tree --write-tree, nothing is changed"

    def merge_dry_run(self, project: Path, mission: str) -> str:
        meta = self._meta(project, mission)
        base, branch = meta.get("base_branch"), self.branch(mission)
        if not base:
            return f"Nothing to merge yet: {branch} is created when the first work package starts."
        if self._git(project, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode:
            return f"{branch} does not exist (already merged and deleted?)"
        out = [f"$ git merge --no-ff {branch}   (into {base}, in {project}; local only, never pushed)", ""]
        log = self._git(project, "log", "--oneline", f"{base}..{branch}", check=False).stdout.strip()
        out += ["Commits:", log or "(none)", ""]
        mt = self._git(project, "merge-tree", "--write-tree", "--name-only", base, branch, check=False)
        if mt.returncode == 0:
            out.append("Merges cleanly.")
        elif mt.returncode == 1:
            # output: the tree id, the conflicted files, a blank line, then git's messages
            files = list(dict.fromkeys(mt.stdout.split("\n\n", 1)[0].splitlines()[1:]))
            out += ["CONFLICTS:", *files[:50]]
        else:
            out.append(f"merge-tree failed: {mt.stderr.strip()[-400:]}")
        stat = self._git(project, "diff", "--stat", f"{base}...{branch}", check=False).stdout.strip()
        out += ["", "Changes:", stat or "(none)"]
        cur = self._git(project, "rev-parse", "--abbrev-ref", "HEAD", check=False).stdout.strip()
        if cur != base:
            out += ["", f"Note: {project} is on {cur}, not {base}: check out {base} before merging."]
        return "\n".join(out)

    def merge(self, project: Path, mission: str, actor: str = "kitty-conductor") -> str:
        """Merge the change branch into its base branch in the main checkout (local, --no-ff), remove the
        worktree and the branch, and mark every WP done. Never pushes. Raises FrameworkError (nothing changed)
        when it can't merge cleanly."""
        wps, _ = self.mission_state(project, mission)
        open_wps = [w.wp_id for w in wps if w.lane not in ("approved", "done")]
        if open_wps:
            raise FrameworkError("NOT_APPROVED", f"not every work package is approved: {', '.join(open_wps)}")
        meta = self._meta(project, mission)
        base, branch, wt = meta.get("base_branch"), self.branch(mission), self.worktree(project, mission)
        if not base:
            raise FrameworkError("NO_BRANCH", "no work package was built on a branch: nothing to merge")
        cur = self._git(project, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if cur != base:
            raise FrameworkError("WRONG_BRANCH", f"{project} is on {cur}: check out {base} to merge into it")
        if self._git(project, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            raise FrameworkError("DIRTY_CHECKOUT", f"{project} has uncommitted changes: commit or stash them first")
        if (wt / ".git").exists() and self._git(wt, "status", "--porcelain").stdout.strip():
            raise FrameworkError("DIRTY_WORKTREE", f"the worktree {wt} has uncommitted changes")
        proc = self._git(project, "merge", "--no-ff", "--no-edit", branch, check=False)
        if proc.returncode != 0:
            self._git(project, "merge", "--abort", check=False)
            raise FrameworkError("MERGE_FAILED", f"git merge {branch} failed and was aborted: "
                                                 f"{(proc.stdout + proc.stderr).strip()[-800:]}")
        head = self._git(project, "rev-parse", "HEAD").stdout.strip()
        leftovers = []
        if (wt / ".git").exists():
            rm = self._git(project, "worktree", "remove", str(wt), check=False)
            if rm.returncode:
                leftovers.append(f"the worktree {wt} was not removed ({(rm.stderr or rm.stdout).strip()[-200:]})")
        br = self._git(project, "branch", "-d", branch, check=False)
        if br.returncode:
            leftovers.append(f"the branch {branch} was not deleted ({(br.stderr or br.stdout).strip()[-200:]})")
        for w in wps:
            if w.lane != "done":
                self._move(project, mission, w.wp_id, "done", actor, f"merged into {base}")
        self._set_meta(project, mission, merged_at=str(time.time()), merge_commit=head)
        text = f"merged {branch} into {base} ({head[:10]})"
        return text + ("; clean up by hand: " + "; ".join(leftovers) if leftovers else "")

    # ---- prompts -------------------------------------------------------------------------------
    def phase_prompt(self, project: Path, mission: str, phase: str, brief: str = "", python: bool | None = None) -> str:
        if phase == "propose":
            if brief:
                return f"/openspec-propose {brief}".strip()
            return (f"Continue the OpenSpec change `{mission}` (openspec/changes/{mission}/): run "
                    f"`openspec status --change {mission} --json`, write whatever artifacts are still missing the "
                    "way the openspec-propose skill does, validate, and commit the change's directory.")
        if phase == "archive":
            return (f"Archive the OpenSpec change `{mission}`: its work is merged into this branch. Run "
                    f"`openspec archive {mission} --yes`, check that openspec/changes/archive/ now holds it and that "
                    "openspec/specs/ was updated as you expect, then commit the result (`git add openspec` then "
                    "`git commit -m \"Archive OpenSpec change " + mission + "\"`). Never push.")
        if phase == "merge":
            return f"(the conductor merges {self.branch(mission)} itself; no agent runs this phase)"
        raise KeyError(phase)

    def system_note(self, role: str, shell_note: str, service_bin: str) -> str:
        if role in OPENSPEC_PIPELINE.phase_roles:
            return PHASE_NOTE.format(phase=role, service=service_bin, shell=shell_note, done=PHASE_DONE.get(role, ""))
        return (SYSTEM_NOTE.format(service=service_bin, shell=shell_note, wp_bin=WP_BIN)
                + (" " + REVIEW_NOTE if role == "review" else ""))

    def finish_instructions(self, role: str) -> str:
        return FINISH[role]

    def nudge_prompt(self, wp: str, lane: str, problem: str, role: str) -> str:
        return NUDGE_PROMPT.format(wp=wp, lane=lane, problem=problem, finish=FINISH[role])

    def chat_prompt(self, message: str, service_bin: str) -> str:
        return CHAT_PROMPT.format(message=message, service=service_bin)

    def handoff_phase_note(self, old_agent: str, phase: str, mission: str) -> str:
        return HANDOFF_PHASE_NOTE.format(old_agent=old_agent, phase=OPENSPEC_PIPELINE.labels.get(phase, phase),
                                         mission=mission)

    def wp_handoff_note(self, role: str, wp: str, workspace: str, old_agent: str) -> str:
        return (f"Previous {role} agent {old_agent} is at its usage limit. You are taking over for {wp} in the "
                f"worktree {workspace}. Inspect `git status`, `git log` and tasks.md first.")

    # ---- permissions -----------------------------------------------------------------------------
    @staticmethod
    def filter_allowed(rules: list[str]) -> list[str]:
        """Configured allowlists are spec-kitty's by default: its commands mean nothing here."""
        return [r for r in rules if not r.startswith("Bash(spec-kitty")]

    def base_allowed(self, role: str | None = None) -> list[str]:
        """Allowed for every role besides its configured allowlist: phases run the OpenSpec CLI, WP roles
        hand their work package on with `kitty-conductor wp`."""
        extra = ["Bash(openspec *)"] if role and self.is_phase(role) else [f"Bash({WP_BIN} *)"] if role else []
        return ["Bash(date)", "Bash(date +*)", "Bash(date -I*)", "Bash(gzip -c *)", *READ_ONLY_OPENSPEC, *extra]

    @staticmethod
    def review_write_rules(sb) -> list[str]:
        """A reviewer may write only its feedback file's directory (Claude Code checks writes against Edit)."""
        return [f"Edit(/{d}/**)" for d in getattr(sb, "writable", [])]

    def is_phase(self, role: str) -> bool:
        return role in OPENSPEC_PIPELINE.phase_roles

    def role_group(self, role: str) -> str:
        if role == "review":
            return "review"
        return "design" if role in OPENSPEC_PIPELINE.design else "closeout" if self.is_phase(role) else "implement"

    def deny_rules(self, role: str) -> list[str]:
        deny = ["Bash(spec-kitty *)"]
        if role != "archive":
            deny += ["Bash(openspec archive*)"]
        return deny

    def agy_deny_rules(self, role: str) -> list[str]:
        deny = ["command(spec-kitty)"]
        if role != "archive":
            deny.append("command(openspec archive)")
        return deny

    def agy_review_write(self, sb) -> list[str]:
        return [f"write_file({d})" for d in getattr(sb, "writable", [])]

    def codex_review_write(self, sb) -> list[Path]:
        return list(getattr(sb, "writable", []))

    def expand_slash_command(self, prompt: str, cwd: Path, agent: str | None = None) -> str:
        """Expand `/openspec-<skill> args` from the skill's SKILL.md for agents without slash commands (agy, codex exec).
        `openspec init` writes skills to .agents/skills/ (and links .claude/skills/, ~/.claude/skills/)."""
        if not prompt.startswith("/openspec-"):
            return prompt
        first_line, _, rest = prompt.partition("\n")
        cmd, _, inline = first_line.partition(" ")
        name = cmd[1:].strip()
        if not re.fullmatch(r"openspec-[A-Za-z0-9._-]+", name):
            return prompt
        args = (inline + ("\n" + rest if rest else "")).strip()
        home = Path.home()
        candidates = [base / name / "SKILL.md" for base in (
            cwd / ".agents" / "skills", cwd / ".agent" / "skills", cwd / ".claude" / "skills",
            home / ".agents" / "skills", home / ".claude" / "skills")]
        return expand_from(candidates, args, append_args=True) or prompt

