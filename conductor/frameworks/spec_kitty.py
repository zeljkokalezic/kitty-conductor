"""spec-kitty backend: a thin wrapper over conductor/kitty.py plus spec-kitty's pipeline, prompts and rules.

Behaviour is exactly what the conductor did before frameworks existed; the scheduler keeps its spec-kitty
specific dispatch path (`spec-kitty agent action`, claim takeover, bulk-edit acknowledgement) and reads the
rest through this class.
"""

from __future__ import annotations

import re
from pathlib import Path

from .. import pipeline as pl
from ..kitty import Kitty
from .base import ActionResult, PipelineConfig, WPState


class SpecKittyFramework:
    name = "spec-kitty"

    def __init__(self, kitty: Kitty | None = None):
        self.kitty = kitty or Kitty()

    # ---- identity & health -----------------------------------------------------
    def pipeline_spec(self) -> PipelineConfig:
        return pl.SPEC_KITTY_PIPELINE

    def check_health(self):
        from ..health import check_spec_kitty
        return check_spec_kitty(self.kitty.binary)

    @staticmethod
    def detect(project: Path) -> bool:
        return (project / ".kittify").is_dir()

    def mission_dir(self, project: Path, mission: str) -> Path:
        return self.kitty.mission_dir(project, mission)

    # ---- reads -------------------------------------------------------------------
    def missions(self, project: Path) -> list[dict]:
        return self.kitty.missions(project)

    def mission_state(self, project: Path, mission: str) -> tuple[list[WPState], dict]:
        """Raises KittyError (a FrameworkError) when spec-kitty can't read the mission."""
        data = self.kitty.mission_state(project, mission)
        titles = self.kitty.wp_titles(project, mission)
        cycles = self.kitty.review_cycles(project, mission)
        lanes = self.kitty.lane_map(project, mission)
        lane_of = {w["wp_id"]: w["lane"] for w in data["work_packages"]}
        wps = []
        for w in data["work_packages"]:
            deps = w.get("dependencies") or []
            wps.append(WPState(
                wp_id=w["wp_id"], lane=w["lane"], deps=deps, title=titles.get(w["wp_id"], ""),
                cycles=cycles.get(w["wp_id"], 0), lane_id=lanes.get(w["wp_id"]),
                # Same rule as `orchestrator-api list-ready`: planned and every dependency approved/done.
                ready=w["lane"] == "planned" and all(lane_of.get(d) in ("approved", "done") for d in deps)))
        return wps, data.get("summary") or {}

    def wp_lane(self, project: Path, mission: str, wp: str) -> str | None:
        data = self.kitty.mission_state(project, mission)
        return next((w["lane"] for w in data["work_packages"] if w["wp_id"] == wp), None)

    def events_mtime(self, project: Path, mission: str) -> float:
        return self.kitty.events_mtime(project, mission)

    def wp_detail(self, project: Path, mission: str, wp: str) -> dict:
        return self.kitty.wp_detail(project, mission, wp)

    def review_cycles(self, project: Path, mission: str) -> dict[str, int]:
        return self.kitty.review_cycles(project, mission)

    def prior_review_files(self, project: Path, mission: str, wp: str) -> list[Path]:
        return list((self.mission_dir(project, mission) / "tasks").glob(f"{wp}-*/review-cycle-*.md"))

    def decisions(self, project: Path, mission: str, status: str | None = "open") -> list[dict]:
        return self.kitty.decisions(project, mission, status)

    def merge_dry_run(self, project: Path, mission: str) -> str:
        return self.kitty.merge_dry_run(project, mission)

    def merge_preview_label(self) -> str:
        return "spec-kitty merge --dry-run"

    def meta(self, project: Path, mission: str) -> dict:
        return self.kitty.meta(project, mission)

    def created_at(self, project: Path, mission: str) -> str:
        return self.kitty.meta(project, mission).get("created_at") or ""

    def phase_artifact(self, project: Path, mission: str, phase: str) -> dict | None:
        mdir = self.mission_dir(project, mission)
        files = {"specify": mdir / "spec.md", "plan": mdir / "plan.md", "tasks": mdir / "tasks.md",
                 "analyze": mdir / "analysis-report.md", "mission-review": self.kitty.review_report(project, mission),
                 "retrospective": self.kitty.retrospective(project, mission)}
        f = files.get(phase)
        if f is None or not f.exists():
            return None
        return artifact_doc(f, blank=phase in ("specify", "plan") and not pl.written(f))

    # ---- WP transitions (orchestrator-api) ----------------------------------------
    def prepare_action(self, project: Path, mission: str, wp: str, role: str, agent: str, *,
                       not_bulk_edit: bool = False, **_ignored) -> ActionResult:
        info = self.kitty.action(project, mission, wp, role, agent, not_bulk_edit=not_bulk_edit)
        return ActionResult(workspace_path=info["workspace_path"], prompt=info["prompt"],
                            stdout=info.get("stdout", ""), prompt_path=info.get("prompt_path"),
                            fix_mode=bool(info.get("fix_mode")))

    def submit_for_review(self, project: Path, mission: str, wp: str, actor: str, policy: dict, note: str):
        self.kitty.mark_subtasks_done(project, mission, wp)
        return self.kitty.submit_for_review(project, mission, wp, actor, policy, note)

    def block(self, project: Path, mission: str, wp: str, actor: str, reason: str):
        return self.kitty.transition(project, mission, wp, "blocked", actor, reason)

    def resume_blocked(self, project: Path, mission: str, wp: str, actor: str, policy: dict, note: str):
        return self.kitty.resume_blocked(project, mission, wp, actor, policy, note)

    def add_history(self, project: Path, mission: str, wp: str, agent: str, note: str) -> None:
        self.kitty.add_history(project, mission, wp, agent, note)

    def check_workspace(self, project: Path, mission: str, wp: str) -> Path | None:
        """The WP's lane worktree, where the check gate runs (read-only `orchestrator-api resolve-workspace`)."""
        ws = self.kitty.resolve_workspace(project, mission, wp).get("workspace_path")
        return Path(ws) if ws else None

    def has_python(self, project: Path) -> bool:
        return self.kitty.has_python(project)

    # ---- prompts --------------------------------------------------------------------
    def phase_prompt(self, project: Path, mission: str, phase: str, brief: str = "",
                     python: bool | None = None) -> str:
        if python is None:
            python = phase != "mission-review" or self.kitty.has_python(project)
        return pl.phase_prompt(phase, mission, brief, python)

    def system_note(self, role: str, shell_note: str, service_bin: str) -> str:
        from .. import agents as ag
        if role in pl.PHASE_ROLES:
            return ag.PHASE_EXTRA.get(role, "") + ag.PHASE_NOTE.format(phase=role, service=service_bin,
                                                                       shell=shell_note)
        return (ag.SYSTEM_NOTE.format(service=service_bin, shell=shell_note)
                + (" " + ag.REVIEW_NOTE if role == "review" else ""))

    def finish_instructions(self, role: str) -> str:
        from ..agents import FINISH
        return FINISH[role]

    def nudge_prompt(self, wp: str, lane: str, problem: str, role: str) -> str:
        from ..agents import NUDGE_PROMPT
        return NUDGE_PROMPT.format(wp=wp, lane=lane, problem=problem, finish=self.finish_instructions(role))

    def chat_prompt(self, message: str, service_bin: str) -> str:
        from ..agents import CHAT_PROMPT
        return CHAT_PROMPT.format(message=message, service=service_bin)

    def handoff_phase_note(self, old_agent: str, phase: str, mission: str) -> str:
        return pl.HANDOFF_PHASE_NOTE.format(old_agent=old_agent, phase=pl.LABELS.get(phase, phase), mission=mission)

    def wp_handoff_note(self, role: str, wp: str, workspace: str, old_agent: str) -> str:
        return (f"Previous {role} agent {old_agent} is at its usage limit. You are taking over "
                f"for {wp} in workspace {workspace}. Inspect git status/log and kitty-specs if needed.")

    # ---- permissions -----------------------------------------------------------------
    def filter_allowed(self, rules: list[str]) -> list[str]:
        return list(rules)

    def base_allowed(self, role: str | None = None) -> list[str]:
        from ..agents import BASE_ALLOWED
        return list(BASE_ALLOWED)

    def deny_rules(self, role: str) -> list[str]:
        if role == "merge":
            return []
        return ["Bash(spec-kitty merge*)", "Bash(spec-kitty agent mission merge*)",
                "Bash(spec-kitty orchestrator-api merge-mission*)"]

    @staticmethod
    def review_write_rules(sb) -> list[str]:
        # Claude Code checks every file write against Edit(path) rules ("//" = absolute path).
        return [f"Edit(/{d}/tasks/*/review-feedback-*.md)" for d in sb.read_only]

    # Antigravity (`agy`) permission rules.
    def agy_deny_rules(self, role: str) -> list[str]:
        if role == "merge":
            return []
        return ["command(spec-kitty merge)", "command(spec-kitty agent mission merge)",
                "command(spec-kitty orchestrator-api merge-mission)"]

    def agy_review_write(self, sb) -> list[str]:
        return [f"write_file({d / 'tasks'})" for d in sb.read_only]

    def codex_review_write(self, sb) -> list[Path]:
        """The reviewer writes its review-feedback-N.md under the mission's tasks/ (Codex permission profile).
        Codex can't scope that to the feedback files, so the folder is writable, as for agy."""
        return [d / "tasks" for d in sb.read_only if (d / "tasks").is_dir()]

    def is_phase(self, role: str) -> bool:
        return role in pl.PHASE_ROLES

    def role_group(self, role: str) -> str:
        """Which configured allowlist a role uses: review | design | closeout | implement."""
        if role == "review":
            return "review"
        return "design" if role in pl.DESIGN else "closeout" if role in pl.CLOSEOUT else "implement"

    def expand_slash_command(self, prompt: str, cwd: Path, agent: str | None = None) -> str:
        """Expand `/spec-kitty.<cmd> ...` from spec-kitty's workflow/command markdown so `agy` and `codex exec`
        get the full instructions directly without needing interactive slash-command expansion. For Codex,
        spec-kitty installs its commands as skills (.agents/skills/spec-kitty.<cmd>/SKILL.md), read only when
        `agent` is "codex"."""
        if not prompt.startswith("/spec-kitty."):
            return prompt
        first_line, _, rest_lines = prompt.partition("\n")
        cmd_tok, _, inline_args = first_line.partition(" ")
        name = cmd_tok[len("/spec-kitty."):].strip()
        if not name or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            return prompt
        args = (inline_args + ("\n" + rest_lines if rest_lines else "")).strip()
        candidates = [
            cwd / ".agent" / "workflows" / f"spec-kitty.{name}.md",
            Path.home() / ".agent" / "workflows" / f"spec-kitty.{name}.md",
            Path.home() / ".claude" / "commands" / f"spec-kitty.{name}.md",
        ]
        skills = [base / f"spec-kitty.{name}" / "SKILL.md"
                  for base in (cwd / ".agents" / "skills", Path.home() / ".agents" / "skills")]
        if agent == "codex":  # its skills first; the other files are rendered for other agents
            return expand_from(skills, args, append_args=True) or expand_from(candidates, args) or prompt
        return expand_from(candidates, args) or prompt


def strip_frontmatter(text: str) -> str:
    if text.startswith("---\n") and "\n---" in text[4:]:
        end = text.index("\n---", 4)
        return text[end + 4:].lstrip("\n")
    return text


def expand_from(candidates: list[Path], args: str, append_args: bool = False) -> str | None:
    """The first readable command/skill file, front matter stripped, `$ARGUMENTS` filled in. Skill files have
    no `$ARGUMENTS` placeholder: with `append_args` the arguments follow the body instead."""
    for path in candidates:
        try:
            body = strip_frontmatter(path.read_text())
        except OSError:
            continue
        if "$ARGUMENTS" in body or not append_args:
            return body.replace("$ARGUMENTS", args).strip()
        return (body.strip() + (f"\n\n## Input\n\n{args}" if args else "")).strip()
    return None


def artifact_doc(f: Path, blank: bool = False) -> dict:
    """One document for the phase page: text (front matter split off), whether it renders as Markdown."""
    text = f.read_text(errors="replace")
    front = ""
    if f.suffix == ".md" and text.startswith("---\n") and "\n---" in text[4:]:  # YAML front matter
        end = text.index("\n---", 4)
        front, text = text[4:end].strip(), text[end + 4:].lstrip("-").lstrip("\n")
    return {"path": str(f), "text": text[:200_000], "md": f.suffix == ".md", "front": front[:20_000],
            "blank": blank}
