"""Agent CLI adapters and prompts.

claude and claude-strata share one adapter: claude-strata is a wrapper that points Claude Code at the
local Strata model and passes every argument through.

Agents never change spec-kitty lanes. They do the work and end with a machine-readable tag; the
conductor then records the outcome through `spec-kitty orchestrator-api` (see the spec-kitty guide
docs/guides/how-to/collaboration/build-custom-orchestrator.md).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .config import AgentCfg, Permissions

SYSTEM_NOTE = (
    "You are running unattended under Kitty Conductor, an orchestrator for spec-kitty. "
    "No human is watching this session and nobody can answer questions. Work only inside the current "
    "workspace. Do NOT run spec-kitty commands that change lanes or status (move-task, transition, "
    "status emit, mark-status): the orchestrator records the outcome from the tag you end your final "
    "message with. The mission's docs (spec, plan, contracts, review feedback) are readable but read-only. "
    "For scratch files and experiments use the scratch directory named at the end of the prompt, written "
    "as a literal path (commands that write through $VARIABLES are refused); you cannot cd to /tmp or other "
    "directories outside the workspace. Prefer simple commands: each part of a compound command (;, &&, |) "
    "must be on the allowlist."
)

IMPLEMENT_PROMPT = """\
# Implement {wp} of spec-kitty mission `{mission}`

You are the implementer. Your workspace is `{workspace}` (a git worktree on branch `{branch}`).
Mission context, if you need it: `{mission_dir}/spec.md`, `{mission_dir}/plan.md`, `{mission_dir}/tasks.md`.

## Work package
{wp_body}
{feedback}
## Rules
1. Implement every subtask of {wp}. Stay within the files the work package owns.
2. Run the project's tests/linters that cover your change and make them pass.
3. Commit all of your work on the current branch: `git add <files> && git commit -m "feat({wp}): <summary>"`.
   Uncommitted work is lost: the orchestrator's for_review gate rejects a lane with no commits.
4. Finish your final message with exactly one of:
   - `<status>done</status>` when everything is implemented, tested and committed;
   - `<status>blocked</status><reason>why you cannot continue</reason>` if you are stuck.
"""

REWORK_FEEDBACK = """
## Reviewer feedback (review cycle {cycle}): address all of it
{feedback}
"""

REVIEW_PROMPT = """\
# Review {wp} of spec-kitty mission `{mission}`

You are the reviewer. The implementation is in `{workspace}` on branch `{branch}`.
Review the commits since `{base}`: `git log --oneline {base}..HEAD` and `git diff {base}...HEAD`.
Mission context: `{mission_dir}/spec.md`, `{mission_dir}/plan.md`.

## Work package being reviewed
{wp_body}

{prior}
## Rules
- Do not edit, create or commit files. You only read, run tests, and judge.
- Check every subtask and acceptance criterion of the work package, run the relevant tests, and look for
  bugs, missing pieces, scope creep outside the WP's owned files, and uncommitted changes.
- Finish your final message with exactly:
  `<verdict>approved</verdict>` or `<verdict>changes_requested</verdict>`
  followed by `<feedback>...</feedback>` containing markdown the implementer can act on
  (for approvals, a short summary of what you verified).
"""

PRIOR_REVIEW = """
## Previous review (cycle {cycle}): verify every point below is now fixed
Source: `{path}`

{feedback}
"""

NUDGE_PROMPT = (
    "Kitty Conductor check: {problem}\n"
    "Fix this now. Remember to end your final message with the required tag "
    "({tag})."
)

_STATUS_RE = re.compile(r"<status>\s*(done|blocked)\s*</status>(?:\s*<reason>(.*?)</reason>)?", re.S | re.I)
_VERDICT_RE = re.compile(r"<verdict>\s*(approved|changes_requested)\s*</verdict>", re.I)
_FEEDBACK_RE = re.compile(r"<feedback>(.*?)</feedback>", re.S | re.I)


def parse_outcome(role: str, text: str | None) -> dict:
    """Extract the agent's tag from its final message. {} if it did not give one."""
    if not text:
        return {}
    if role == "implement":
        matches = list(_STATUS_RE.finditer(text))
        if not matches:
            return {}
        m = matches[-1]
        return {"status": m.group(1).lower(), "reason": (m.group(2) or "").strip()}
    matches = list(_VERDICT_RE.finditer(text))
    if not matches:
        return {}
    fb = _FEEDBACK_RE.findall(text)
    return {"verdict": matches[-1].group(1).lower(), "feedback": fb[-1].strip() if fb else ""}


@dataclass
class Launch:
    argv: list[str]
    stdin: str
    cwd: Path
    env: dict[str, str] | None = None


@dataclass
class Sandbox:
    """What a run may touch besides its worktree."""
    read_only: list[Path]     # e.g. the mission's kitty-specs dir: readable, Edit/Write denied
    scratch: Path             # per-run $TMPDIR, read/write


class ClaudeAdapter:
    def __init__(self, cfg: AgentCfg, perms: Permissions):
        self.cfg = cfg
        self.perms = perms

    def _common(self, role: str, sb: Sandbox | None) -> list[str]:
        args = ["--output-format", "stream-json", "--verbose",
                "--permission-mode", self.perms.permission_mode,
                "--append-system-prompt", SYSTEM_NOTE]
        if self.cfg.model:
            args += ["--model", self.cfg.model]
        args += self.cfg.extra_args
        deny: list[str] = []
        if sb:
            for d in [*sb.read_only, sb.scratch]:
                args += ["--add-dir", str(d)]
            for d in sb.read_only:  # "//" = absolute path in Claude Code permission rules
                deny += [f"Edit(/{d}/**)", f"Write(/{d}/**)", f"NotebookEdit(/{d}/**)"]
        if role == "review":
            deny += ["Edit", "Write", "NotebookEdit"]
        tools = self.perms.review_allowed_tools if role == "review" else self.perms.allowed_tools
        if deny:
            args += ["--disallowedTools", *deny]
        if tools:
            # Variadic flags go last; the prompt is sent on stdin so nothing gets swallowed.
            args += ["--allowedTools", *tools]
        return args

    @staticmethod
    def _env(sb: Sandbox | None) -> dict[str, str] | None:
        if not sb:
            return None
        sb.scratch.mkdir(parents=True, exist_ok=True)
        return {"TMPDIR": str(sb.scratch), "TMP": str(sb.scratch), "TEMP": str(sb.scratch)}

    @staticmethod
    def _footer(prompt: str, sb: Sandbox | None) -> str:
        if not sb:
            return prompt
        return (f"{prompt}\n\n---\nScratch directory for this run (read/write; use this literal path, not /tmp "
                f"or $TMPDIR): {sb.scratch}\n")

    def start(self, role: str, prompt: str, cwd: Path, session_id: str, sb: Sandbox | None = None) -> Launch:
        return Launch([self.cfg.binary, "-p", "--session-id", session_id, *self._common(role, sb)],
                      self._footer(prompt, sb), cwd, self._env(sb))

    def resume(self, role: str, prompt: str, cwd: Path, session_id: str, sb: Sandbox | None = None) -> Launch:
        return Launch([self.cfg.binary, "-p", "--resume", session_id, *self._common(role, sb)],
                      self._footer(prompt, sb), cwd, self._env(sb))


def parse_result(log_path: Path) -> dict:
    """Pull cost / final message out of a stream-json log (last `result` event)."""
    out: dict = {}
    if not log_path.exists():
        return out
    with log_path.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - 512_000))
        tail = fh.read().decode("utf-8", "replace")
    for line in reversed(tail.splitlines()):
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "result":
            out["cost_usd"] = ev.get("total_cost_usd")
            out["is_error"] = ev.get("is_error")
            res = ev.get("result")
            out["text"] = res if isinstance(res, str) else (json.dumps(res) if res else "")
            out["summary"] = (out["text"] or ev.get("subtype") or "")[:4000]
            break
    return out


def render_event(line: str) -> dict | None:
    """Turn one stream-json line into a compact {kind, text} item for the run transcript."""
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return {"kind": "raw", "text": line.rstrip()} if line.strip() else None
    t = ev.get("type")
    if t == "system" and ev.get("subtype") == "init":
        return {"kind": "system", "text": f"session {ev.get('session_id')} · model {ev.get('model')} · cwd {ev.get('cwd')}"}
    if t in ("assistant", "user"):
        items = []
        for block in (ev.get("message") or {}).get("content") or []:
            if not isinstance(block, dict):
                continue
            bt = block.get("type")
            if bt == "text" and block.get("text", "").strip():
                items.append({"kind": "text", "text": block["text"]})
            elif bt == "tool_use":
                inp = block.get("input") or {}
                brief = inp.get("command") or inp.get("file_path") or inp.get("pattern") or json.dumps(inp)[:300]
                items.append({"kind": "tool", "text": f"{block.get('name')}: {brief}"})
            elif bt == "tool_result":
                c = block.get("content")
                if isinstance(c, list):
                    c = " ".join(x.get("text", "") for x in c if isinstance(x, dict))
                items.append({"kind": "error" if block.get("is_error") else "result", "text": str(c or "")[:1500]})
        if not items:
            return None
        return items[0] if len(items) == 1 else {"kind": "multi", "items": items}
    if t == "result":
        cost = ev.get("total_cost_usd")
        return {"kind": "final", "text": f"[{ev.get('subtype')}] cost ${cost if cost is not None else '?'} · "
                                          f"{ev.get('num_turns')} turns\n{ev.get('result') or ''}"}
    return None
