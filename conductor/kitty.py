"""Adapter around the spec-kitty CLI. spec-kitty owns all WP state; we only call its commands."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import yaml

LANES = ("planned", "claimed", "in_progress", "for_review", "in_review",
         "approved", "done", "blocked", "canceled")


class KittyError(Exception):
    def __init__(self, code: str, message: str, data: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.data = data or {}


def parse_envelope(stdout: str) -> dict:
    """Return the envelope's data, raising KittyError on failure."""
    line = next((l for l in reversed(stdout.strip().splitlines()) if l.startswith("{")), None)
    if line is None:
        raise KittyError("NO_ENVELOPE", stdout.strip()[-2000:] or "empty output")
    try:
        env = json.loads(line)
    except json.JSONDecodeError as e:
        raise KittyError("BAD_ENVELOPE", f"{e}: {line[:500]}") from e
    if not env.get("success"):
        data = env.get("data") or {}
        raise KittyError(env.get("error_code") or "UNKNOWN",
                         data.get("message") or json.dumps(data)[:2000], data)
    return env.get("data") or {}


_WORKSPACE_RE = re.compile(r"Workspace:\s*cd\s+(\S.*?)\s*$", re.M)
_PROMPT_RE = re.compile(r"NEXT STEP:.*?\n\s*cat\s+(\S.*?)\s*$", re.M | re.S)


def parse_action_output(code: int, stdout: str, stderr: str) -> dict:
    out = (stdout or "") + ("\n" + stderr if stderr else "")
    ws = _WORKSPACE_RE.search(stdout or "")
    pr = _PROMPT_RE.search(stdout or "")
    if code != 0 or not ws or not pr:
        err = next((l.strip() for l in out.splitlines() if l.strip().startswith("Error")), None)
        raise KittyError("ACTION_FAILED", err or out.strip()[-800:] or f"exit {code}")
    prompt_path = Path(pr.group(1))
    try:
        prompt = prompt_path.read_text()
    except OSError as e:
        raise KittyError("ACTION_FAILED", f"prompt file {prompt_path} unreadable: {e}") from e
    return {"stdout": stdout, "workspace_path": ws.group(1), "prompt_path": str(prompt_path), "prompt": prompt,
            "fix_mode": "Fix mode" in stdout}


class Kitty:
    def __init__(self, binary: str = "spec-kitty", timeout: int = 300):
        self.binary = binary
        self.timeout = timeout

    def _run(self, project: Path, args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
        # Notes end up in tasks/*.md, where spec-kitty's issue-matrix gate reads any `#123` as a GitHub issue.
        args = [re.sub(r"#(?=\d)", "", a) if i and args[i - 1] == "--note" else a for i, a in enumerate(args)]
        try:
            return subprocess.run(
                [self.binary, *args], cwd=cwd or project, capture_output=True, text=True,
                timeout=self.timeout, stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as e:  # callers handle KittyError; a raw timeout would abort the tick
            raise KittyError("TIMEOUT", f"spec-kitty {' '.join(args[:3])} timed out after {self.timeout}s") from e

    def api(self, project: Path, command: str, **opts: str | None) -> dict:
        args = ["orchestrator-api", command]
        for k, v in opts.items():
            if v is not None:
                args += [f"--{k.replace('_', '-')}", v]
        return parse_envelope(self._run(project, args).stdout)

    # ---- reads -------------------------------------------------------------
    def missions(self, project: Path) -> list[dict]:
        proc = self._run(project, ["dashboard", "--json"])
        reg = json.loads(proc.stdout)
        out = []
        for mid in reg.get("display_order") or list(reg["missions"]):
            m = dict(reg["missions"][mid])
            meta = Path(m["feature_dir"]) / "meta.json"
            if meta.exists():
                m["friendly_name"] = json.loads(meta.read_text()).get("friendly_name")
            out.append(m)
        return out

    def mission_state(self, project: Path, mission: str) -> dict:
        return self.api(project, "mission-state", mission=mission)

    def list_ready(self, project: Path, mission: str) -> list[str]:
        data = self.api(project, "list-ready", mission=mission)
        return [w["wp_id"] if isinstance(w, dict) else w for w in data.get("ready_work_packages", [])]

    def resolve_workspace(self, project: Path, mission: str, wp: str) -> dict:
        """Read-only: {workspace_path, prompt_path, lane_id, ...} for a WP that is already claimed."""
        return self.api(project, "resolve-workspace", mission=mission, wp=wp)

    def lane_map(self, project: Path, mission: str) -> dict[str, str]:
        """WP id -> execution lane id. WPs in one lane share a worktree, so never run two at once."""
        f = self.mission_dir(project, mission) / "lanes.json"
        if not f.exists():
            return {}
        try:
            data = json.loads(f.read_text())
        except json.JSONDecodeError:
            return {}
        return {wp: lane["lane_id"] for lane in data.get("lanes", []) for wp in lane.get("wp_ids", [])}

    def events_mtime(self, project: Path, mission: str) -> float:
        f = self.mission_dir(project, mission) / "status.events.jsonl"
        return f.stat().st_mtime if f.exists() else 0.0

    @staticmethod
    def mission_dir(project: Path, mission: str) -> Path:
        return project / "kitty-specs" / mission

    def wp_titles(self, project: Path, mission: str) -> dict[str, str]:
        titles = {}
        for f in sorted((self.mission_dir(project, mission) / "tasks").glob("WP*.md")):
            text = f.read_text()
            if text.startswith("---"):
                try:
                    fm = yaml.safe_load(text.split("---", 2)[1]) or {}
                    titles[fm.get("work_package_id", f.stem[:4])] = fm.get("title", f.stem)
                except yaml.YAMLError:
                    pass
        return titles

    def wp_file(self, project: Path, mission: str, wp: str) -> tuple[Path, dict, str] | None:
        """(path, frontmatter, markdown body) of the WP's task file."""
        for f in (self.mission_dir(project, mission) / "tasks").glob(f"{wp}*.md"):
            text = f.read_text()
            if text.startswith("---"):
                _, fm_text, body = text.split("---", 2)
                fm = yaml.safe_load(fm_text) or {}
                if fm.get("work_package_id") == wp:
                    return f, fm, body.lstrip()
        return None

    def wp_subtasks(self, project: Path, mission: str, wp: str) -> list[str]:
        """The WP's authored subtask roster (frontmatter `subtasks:`), which spec-kitty's for_review gate checks."""
        found = self.wp_file(project, mission, wp)
        return [str(t) for t in (found[1].get("subtasks") or [])] if found else []

    def wp_detail(self, project: Path, mission: str, wp: str) -> dict:
        """Everything the WP detail page shows on the task side. Read only."""
        mdir = self.mission_dir(project, mission)
        found = self.wp_file(project, mission, wp)
        path, fm, body = found if found else (None, {}, "")
        status: dict = {}
        sj = mdir / "status.json"
        if sj.exists():
            try:
                status = (json.loads(sj.read_text()).get("work_packages") or {}).get(wp) or {}
            except json.JSONDecodeError:
                pass
        descs = {}
        tasks_md = mdir / "tasks.md"
        if tasks_md.exists():
            for m in re.finditer(r"^\|\s*(T\d+)\s*\|\s*(.+?)\s*\|\s*(WP\d+)\s*\|", tasks_md.read_text(), re.M):
                if m.group(3) == wp:
                    descs[m.group(1)] = m.group(2)
        sub_status = status.get("subtasks") or {}
        subtasks = [{"id": str(t), "desc": descs.get(str(t), ""), "status": sub_status.get(str(t), "planned")}
                    for t in fm.get("subtasks") or []]
        return {"path": path, "frontmatter": fm, "body": body, "subtasks": subtasks, "status": status}

    def review_cycles(self, project: Path, mission: str) -> dict[str, int]:
        """Rejections per WP, counted from the canonical event log (read only)."""
        counts: dict[str, int] = {}
        log = self.mission_dir(project, mission) / "status.events.jsonl"
        if not log.exists():
            return counts
        for line in log.read_text().splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            rr = e.get("review_result") or {}
            if rr.get("verdict") == "changes_requested" and e.get("wp_id"):
                counts[e["wp_id"]] = counts.get(e["wp_id"], 0) + 1
        return counts

    # ---- writes: orchestrator-api only (docs/guides/how-to/collaboration/build-custom-orchestrator.md)
    def action(self, project: Path, mission: str, wp: str, role: str, agent: str, timeout: int = 1800,
               not_bulk_edit: bool = False) -> dict:
        """Run `spec-kitty agent action implement|review` (what /spec-kitty.implement and /spec-kitty.review
        do): it claims the WP, prepares the workspace and writes spec-kitty's own agent prompt (fix-mode prompt
        on rework, checklist and baseline on review). Returns the stdout, workspace and prompt text.
        `not_bulk_edit`: the human confirmed the mission isn't a bulk edit although its spec reads like one
        (implement only: spec-kitty asks again on every claim, and `change_mode` has no "not bulk" value)."""
        ack = ["--acknowledge-not-bulk-edit"] if not_bulk_edit and role == "implement" else []
        try:
            proc = subprocess.run([self.binary, "agent", "action", role, wp, "--mission", mission, "--agent", agent,
                                   *ack], cwd=project, capture_output=True, text=True, timeout=timeout,
                                  stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as e:
            raise KittyError("ACTION_FAILED", f"spec-kitty agent action {role} timed out after {timeout}s") from e
        return parse_action_output(proc.returncode, proc.stdout, proc.stderr)

    # ---- mission lifecycle (read-only) ------------------------------------------
    def meta(self, project: Path, mission: str) -> dict:
        try:
            return json.loads((self.mission_dir(project, mission) / "meta.json").read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    def decisions(self, project: Path, mission: str, status: str | None = "open") -> list[dict]:
        """Decision Moments from the mission's ledger (what `design-status` reports as open_decisions),
        with question and options for the dashboard."""
        try:
            idx = json.loads((self.mission_dir(project, mission) / "decisions" / "index.json").read_text())
        except (OSError, json.JSONDecodeError):
            return []
        out = []
        for e in idx.get("entries") or []:
            if status is None or e.get("status") == status:
                out.append({"decision_id": e.get("decision_id"), "origin": e.get("origin_flow"),
                            "question": e.get("question") or e.get("input_key") or "",
                            "options": e.get("options") or [], "status": e.get("status"),
                            "final_answer": e.get("final_answer"), "created_at": e.get("created_at")})
        return out

    REVIEW_REPORTS = ("mission-review-report.md", "mission-review.md")

    def review_report(self, project: Path, mission: str) -> Path:
        """`spec-kitty review` writes mission-review-report.md; when that command can't run, the
        spec-kitty-mission-review skill's hand-written report (mission-review.md) counts too."""
        mdir = self.mission_dir(project, mission)
        return next((mdir / n for n in self.REVIEW_REPORTS if (mdir / n).exists()), mdir / self.REVIEW_REPORTS[0])

    @staticmethod
    def has_python(project: Path) -> bool:
        """Whether the project tracks any Python source. `spec-kitty review`'s dead-code and BLE001 gates only
        scan Python: without any, its dead-code gate reports 'undeterminable' as a fail verdict. Unknown -> True."""
        try:
            proc = subprocess.run(["git", "ls-files", "--", "*.py", "*.pyi"], cwd=project, capture_output=True,
                                  text=True, timeout=30, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return True
        return proc.returncode != 0 or bool(proc.stdout.strip())

    def retrospective(self, project: Path, mission: str) -> Path | None:
        """kitty-specs/<slug>/retrospective.yaml (canonical), or the legacy .kittify/missions/<id>/ record."""
        canonical = self.mission_dir(project, mission) / "retrospective.yaml"
        if canonical.exists():
            return canonical
        mid = self.meta(project, mission).get("mission_id")
        legacy = project / ".kittify" / "missions" / mid / "retrospective.yaml" if mid else None
        return legacy if legacy and legacy.exists() else None

    def merge_dry_run(self, project: Path, mission: str) -> str:
        proc = subprocess.run([self.binary, "merge", "--mission", mission, "--dry-run"], cwd=project,
                              capture_output=True, text=True, timeout=self.timeout, stdin=subprocess.DEVNULL)
        return re.sub(r"\x1b\[[0-9;]*m", "", (proc.stdout + ("\n" + proc.stderr if proc.stderr.strip() else ""))).strip()

    def start_implementation(self, project: Path, mission: str, wp: str, actor: str, policy: dict) -> dict:
        """planned -> claimed -> in_progress; creates the lane worktree. Returns workspace_path, prompt_path, ..."""
        return self.api(project, "start-implementation", mission=mission, wp=wp, actor=actor,
                        policy=json.dumps(policy))

    def start_review(self, project: Path, mission: str, wp: str, actor: str, policy: dict, review_ref: str) -> dict:
        """for_review -> in_review."""
        return self.api(project, "start-review", mission=mission, wp=wp, actor=actor,
                        policy=json.dumps(policy), review_ref=review_ref)

    def mark_subtasks_done(self, project: Path, mission: str, wp: str) -> list[str]:
        """Record the WP's subtasks as done (event-sourced). In 3.2.7 the for_review gate ignores
        `--subtasks-complete` and infers completion from these events, and orchestrator-api has no
        subtask command, so this one step uses the host CLI."""
        ids = self.wp_subtasks(project, mission, wp)
        if not ids:
            return []
        proc = self._run(project, ["agent", "tasks", "mark-status", *ids, "--status", "done",
                                   "--mission", mission, "--json"])
        if proc.returncode != 0:
            raise KittyError("MARK_STATUS_FAILED", (proc.stdout + proc.stderr).strip()[-1500:])
        return ids

    def add_history(self, project: Path, mission: str, wp: str, agent: str, note: str) -> None:
        """Append a line to the WP file's `## Activity Log`. In 3.2.7 only the host CLI writes that section;
        orchestrator-api `append-history` records an event-log note only."""
        proc = self._run(project, ["agent", "tasks", "add-history", wp, "--mission", mission, "--agent", agent,
                                   "--note", note, "--json"])
        if proc.returncode != 0:
            raise KittyError("ADD_HISTORY_FAILED", (proc.stdout + proc.stderr).strip()[-800:])

    def submit_for_review(self, project: Path, mission: str, wp: str, actor: str, policy: dict, note: str) -> dict:
        """in_progress -> for_review. spec-kitty's commit gate rejects it if the lane has no commits."""
        args = ["orchestrator-api", "transition", "--mission", mission, "--wp", wp, "--to", "for_review",
                "--actor", actor, "--policy", json.dumps(policy), "--note", note,
                "--subtasks-complete", "--implementation-evidence-present"]
        return parse_envelope(self._run(project, args).stdout)

    def record_verdict(self, project: Path, mission: str, wp: str, actor: str, policy: dict,
                       verdict: str, review_ref: str, feedback_path: Path | None, note: str) -> dict:
        """in_review -> approved, or -> in_progress (rework) with the structured review result."""
        result = {"reviewer": actor, "verdict": verdict, "reference": review_ref}
        if feedback_path:
            result["feedback_path"] = str(feedback_path)
        to = "approved" if verdict == "approved" else "in_progress"
        return self.api(project, "transition", mission=mission, wp=wp, to=to, actor=actor,
                        policy=json.dumps(policy), review_ref=review_ref,
                        review_result_json=json.dumps(result), note=note)

    def resume_blocked(self, project: Path, mission: str, wp: str, actor: str, policy: dict, note: str) -> dict:
        """blocked -> in_progress (the only way out of blocked besides canceled)."""
        return self.api(project, "transition", mission=mission, wp=wp, to="in_progress", actor=actor,
                        policy=json.dumps(policy), note=note)

    def transition(self, project: Path, mission: str, wp: str, to: str, actor: str, note: str | None = None) -> dict:
        """Lanes that need no policy (blocked, planned, canceled)."""
        return self.api(project, "transition", mission=mission, wp=wp, to=to, actor=actor, note=note)
