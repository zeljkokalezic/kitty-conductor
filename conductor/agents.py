"""Agent CLI adapters and prompts.

claude, claude-strata and claude-maya share one adapter: claude-strata and claude-maya are wrappers
that point Claude Code at a local model server (Strata app / Project Maya) and pass every argument through.

Agents work the native spec-kitty way. The conductor runs `spec-kitty agent action implement|review`
(exactly what /spec-kitty.implement and /spec-kitty.review run) and hands the agent spec-kitty's own
prompt; the agent finishes with spec-kitty's commands (mark-status, move-task). The conductor watches
lanes, nudges, escalates and flags.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import AgentCfg, Permissions
from .pipeline import CLOSEOUT, DESIGN, PHASE_ROLES

SYSTEM_NOTE = (
    "You are running unattended under Kitty Conductor, which dispatches spec-kitty work packages to agents. "
    "No human is watching and nobody can answer questions, so never stop to ask. "
    "Follow the spec-kitty command output exactly and treat it as authoritative: read the prompt file it "
    "points to, do the work in the workspace it names, and finish by running the spec-kitty commands it "
    "gives you (mark-status / move-task). The WP is only handed on when you run the final move-task. "
    "If you genuinely cannot proceed, run `spec-kitty agent tasks move-task <WP> --to blocked --mission "
    "<mission> --note \"<why>\"` instead of stopping silently. "
    "Mission docs under kitty-specs/ are read-only for you except through spec-kitty commands; reviewers "
    "write their feedback file (review-feedback-N.md) with the Write tool, not a shell redirect. "
    "When a spec-kitty gate refuses a move and prints its own remediation commands (for example restoring "
    "kitty-specs/ on a lane branch from the planning branch and committing), run exactly those commands and retry; "
    "block only if the printed remediation fails or there is none. "
    "Prefer simple commands: each part of a compound command (;, &&, |) must be on the allowlist, and "
    "commands that write through $VARIABLES are refused. " + "{shell}"
    "A refused command is not evidence: if you could not check something, say you could not check it, "
    "never report what you guessed the result would be. "
    "Long-running processes (dev servers, previews, benchmarks) die with your session, so never start them "
    "yourself; run `{service} start -- <command>` instead (e.g. `{service} start -- npm run dev`). The "
    "conductor keeps it running, shows it to the human, and prints its URL and log. "
    "`{service} logs <id>`, `{service} wait <id>` (until it exits) and `{service} stop <id>` work too."
)

SERVICE_BIN = str(Path(sys.executable).parent / "kitty-conductor") + " service"

# Extra instructions for single phases.
PHASE_EXTRA = {
    "specify": ("When you create the mission (`spec-kitty agent mission create`), pass `--topology lanes`: the "
                "conductor's WP loop runs on lane worktrees, and in the coord topology spec-kitty's lane guards "
                "refuse each other's fixes. "),
}

PHASE_NOTE = (
    "You are running unattended under Kitty Conductor, which drives a spec-kitty mission through its phases "
    "(specify, plan, tasks, analyze, implement/review, accept, merge, mission review, retrospective). This "
    "session runs ONE phase: {phase}. Follow the spec-kitty command or skill you were given exactly and treat its "
    "output as authoritative. The human is not watching live and there is no question UI: whenever the command "
    "tells you to ask the user (interview questions, confirmations, findings to address, verdicts only a person "
    "can give), open a Decision Moment (one per question; the dashboard turns its options into answer buttons, so keep "
    "them in step with what you ask), write the question with its options as your FINAL "
    "message, and end your turn. The human answers on the dashboard and this session is resumed with the answer. "
    "Never invent an answer, never skip a confirmation the command requires, and never start the next phase: the "
    "conductor does that. When this phase's command has fully completed (artifacts written and committed as the "
    "command says), end your final message with a line containing only: PHASE COMPLETE. Never write that line "
    "while you are waiting for the human. Never push to a remote. "
    "A refused command is not evidence: if you could not check something, say so. "
    "Prefer simple commands: each part of a compound command (;, &&, |) must be on the allowlist, and commands "
    "that write through $VARIABLES are refused. " + "{shell}"
    "If spec-kitty fails because of its own installation (a missing package in its environment, a broken "
    "install), do not repair or investigate the install: quote the exact error in your final message and carry "
    "on with the rest of the phase by hand where the command's instructions allow it. "
    "Long-running processes die with your session: start dev servers with `{service} start -- <command>`."
)

# Command forms Claude Code refuses without a human to approve them (seen in conductor runs).
SHELL_NOTE = (
    "Run git in another directory with `git -C <path> ...`, never `cd <path> && git ...` (that form needs an "
    "approval nobody can give). Command substitution like $(...) or backticks is refused: run the inner "
    "command first and use its output. Also refused: variable prefixes (`FOO=1 node ...`: pass it as an "
    "argument or set it inside the script), `bash`/`sh` scripts (write a .mjs and run it with node), "
    "node_modules/.bin paths (use `npx <tool>`), and globs given to sed, rm, cp or mv (name each file). "
    "Only read files inside your working directories and the extra directories you were given. "
)

# Read-only commands every role may run, whatever its configured allowlist: spec-kitty's own WP prompts tell
# implementers and reviewers to load charter sections, and agents time-stamp evidence and measure bundles.
BASE_ALLOWED = ["Bash(spec-kitty charter context *)", "Bash(date)", "Bash(date +*)", "Bash(date -I*)",
                "Bash(gzip -c *)"]


CHAT_PROMPT = (
    "Message from the human, typed into the Kitty Conductor dashboard:\n\n{message}\n\n"
    "---\nDo what they ask and reply briefly; they read your final message on the dashboard and can answer it. "
    "Start servers and other long-running processes with `{service} start -- <command>` so they stay up while "
    "the human uses them. If they answer a question, continue your command from there (resolve the Decision "
    "Moment if one is open: `spec-kitty agent decision resolve`). If their message doesn't settle it (a question "
    "back, a request for more information), leave it open; if you then re-ask with different options, cancel the "
    "old Decision Moment and open a new one with the new options, because the dashboard shows the ledger's "
    "options as answer buttons. Each separate question you ask needs its own Decision Moment. "
    "If they confirm the work is complete, finish as your instructions say (for a work "
    "package: mark-status, then move-task). If you need more from them, end your reply with your question."
)

REVIEW_NOTE = (
    "Review policy: judge the work package against its own subtasks, requirements and acceptance criteria. "
    "Request changes only when a requirement or acceptance criterion is not met, or the delivered "
    "code/output is incorrect. Hardening ideas, rare edge cases outside the WP's stated scope and style "
    "nits are NOT blocking: approve, and list them as follow-ups in your approval note. Before requesting "
    "changes on a WP that was already reviewed, check whether earlier cycles' issues were fixed and say so."
)

IMPLEMENT_COMMAND = "/spec-kitty.implement {wp} --mission {mission}"
REVIEW_COMMAND = "/spec-kitty.review {wp} --mission {mission}"

NUDGE_PROMPT = (
    "Kitty Conductor check: your session ended but {wp} is still in lane '{lane}'. {problem}\n"
    "Finish now: complete any remaining work, then run the spec-kitty command(s) from the original "
    "instructions that hand the work package on ({finish}). If you cannot proceed, move it to blocked with a note."
)
FINISH = {
    "implement": "commit your work, `spec-kitty agent tasks mark-status <subtasks> --status done`, then "
                 "`spec-kitty agent tasks move-task <WP> --to for_review`",
    "review": "`move-task --to approved`, or write the feedback file and `move-task --to planned "
              "--review-feedback-file <file>`",
}


@dataclass
class Launch:
    argv: list[str]
    stdin: str
    cwd: Path
    env: dict[str, str] | None = None


@dataclass
class Sandbox:
    """What a run may touch besides its worktree."""
    read_only: list[Path]     # e.g. the mission's kitty-specs dir, the conductor's review records: Edit/Write denied
    scratch: Path             # per-run $TMPDIR, read/write


class ClaudeAdapter:
    def __init__(self, cfg: AgentCfg, perms: Permissions):
        self.cfg = cfg
        self.perms = perms

    def _common(self, role: str, sb: Sandbox | None, cwd: Path | None = None) -> list[str]:
        if role in PHASE_ROLES:
            note = PHASE_EXTRA.get(role, "") + PHASE_NOTE.format(phase=role, service=SERVICE_BIN, shell=SHELL_NOTE)
        else:
            note = (SYSTEM_NOTE.format(service=SERVICE_BIN, shell=SHELL_NOTE)
                    + (" " + REVIEW_NOTE if role == "review" else ""))
        if sb:
            note += f" Scratch directory for this run (read/write; use this literal path, not /tmp): {sb.scratch}"
        # Reviewers run in default mode: any edit not explicitly allowed below is refused (no human to ask).
        mode = "default" if role == "review" else self.perms.permission_mode
        args = ["--output-format", "stream-json", "--verbose", "--permission-mode", mode,
                "--append-system-prompt", note]
        if self.cfg.model:
            args += ["--model", self.cfg.model]
        args += self.cfg.extra_args
        allow = list(self.perms.review_allowed_tools if role == "review"
                     else self.perms.design_allowed_tools if role in DESIGN
                     else self.perms.closeout_allowed_tools if role in CLOSEOUT
                     else self.perms.allowed_tools)
        if cwd:  # agents follow SHELL_NOTE and write `git -C <their own dir> diff ...`: same command, same rule
            allow += [f"Bash(git -C {cwd} {r[len('Bash(git '):]}" for r in list(allow)
                      if r.startswith("Bash(git ") and r != "Bash(git *)"]
        allow += [r for r in BASE_ALLOWED if r not in allow]
        allow.append(f"Bash({SERVICE_BIN} *)")
        deny: list[str] = ["NotebookEdit"] if role == "review" else []
        # Nothing the conductor starts ever publishes: no pushes, and only the merge phase merges.
        deny += ["Bash(git push*)", "Bash(* --push*)"]
        if role != "merge":
            deny += ["Bash(spec-kitty merge*)", "Bash(spec-kitty agent mission merge*)",
                     "Bash(spec-kitty orchestrator-api merge-mission*)"]
        if sb:  # "//" = absolute path in Claude Code permission rules
            for d in [*sb.read_only, sb.scratch]:
                args += ["--add-dir", str(d)]
            if role == "review":
                # Claude Code checks every file write against Edit(path) rules: a path-scoped Write(path) allow
                # rule is ignored, which refused the reviewer's feedback file.
                allow += [f"Edit(/{d}/tasks/*/review-feedback-*.md)" for d in sb.read_only]
                allow += [f"Edit(/{sb.scratch}/**)"]
            else:  # phases write kitty-specs/ through spec-kitty (it isn't in their read_only list)
                for d in sb.read_only:
                    deny += [f"Edit(/{d}/**)", f"Write(/{d}/**)", f"NotebookEdit(/{d}/**)"]
        if deny:
            args += ["--disallowedTools", *deny]
        if allow:
            # Variadic flags go last; the prompt is sent on stdin so nothing gets swallowed.
            args += ["--allowedTools", *allow]
        return args

    @staticmethod
    def _env(sb: Sandbox | None) -> dict[str, str] | None:
        if not sb:
            return None
        sb.scratch.mkdir(parents=True, exist_ok=True)
        return {"TMPDIR": str(sb.scratch), "TMP": str(sb.scratch), "TEMP": str(sb.scratch)}

    def start(self, role: str, prompt: str, cwd: Path, session_id: str, sb: Sandbox | None = None) -> Launch:
        return Launch([self.cfg.binary, "-p", "--session-id", session_id, *self._common(role, sb, cwd)],
                      prompt, cwd, self._env(sb))

    def resume(self, role: str, prompt: str, cwd: Path, session_id: str, sb: Sandbox | None = None) -> Launch:
        return Launch([self.cfg.binary, "-p", "--resume", session_id, *self._common(role, sb, cwd)],
                      prompt, cwd, self._env(sb))


USAGE_LIMIT = "usage_limit_reached"   # the result event's api_error when the plan limit cut a run off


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
            out["api_error"] = ev.get("api_error")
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
