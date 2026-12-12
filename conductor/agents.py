"""Agent CLI adapters and prompts.

claude, claude-strata and claude-maya share ClaudeAdapter: claude-strata and claude-maya are wrappers
that point Claude Code at a local model server (Strata app / Project Maya) and pass every argument through.
Antigravity CLI (`agy`) uses AgyAdapter, translating permissions, sandbox paths, phase workflows, and
stream-json events.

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

# Command forms Antigravity disables prefix matching on (and general path rules).
AGY_SHELL_NOTE = (
    "Run git in another directory with `git -C <path> ...`, never `cd <path> && git ...`. "
    "Command substitution like $(...) or backticks, arithmetic expansion $((...)), and brace expansion {a,b} "
    "are refused by the permission rules: run the inner command separately first and use its output. "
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
    display_prompt: str | None = None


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


def translate_bash_to_agy(rule: str) -> str | None:
    """Translate a Claude-style `Bash(...)` allowlist entry to an Antigravity `command(...)` rule."""
    if not (rule.startswith("Bash(") and rule.endswith(")")):
        return None
    inner = rule[5:-1].strip()
    if not inner:
        return None
    if inner.endswith(" *") and "*" not in inner[:-2]:
        prefix = inner[:-2].strip()
        return f"command({prefix})" if prefix else "command(*)"
    if "*" not in inner:
        return f"command({inner})"
    parts = [re.escape(part).replace(r"\ ", " ") for part in inner.split("*")]
    return f"command(regex:{'.*'.join(parts)})"


def _strip_frontmatter(text: str) -> str:
    if text.startswith("---\n") and "\n---" in text[4:]:
        end = text.index("\n---", 4)
        return text[end + 4:].lstrip("\n")
    return text


class AgyAdapter:
    """Adapter for Google Antigravity CLI (`agy`)."""

    def __init__(self, cfg: AgentCfg, perms: Permissions):
        self.cfg = cfg
        self.perms = perms

    @staticmethod
    def _env(sb: Sandbox | None) -> dict[str, str] | None:
        return ClaudeAdapter._env(sb)

    def _note(self, role: str, sb: Sandbox | None) -> str:
        if role in PHASE_ROLES:
            note = PHASE_EXTRA.get(role, "") + PHASE_NOTE.format(phase=role, service=SERVICE_BIN, shell=AGY_SHELL_NOTE)
        else:
            note = (SYSTEM_NOTE.format(service=SERVICE_BIN, shell=AGY_SHELL_NOTE)
                    + (" " + REVIEW_NOTE if role == "review" else ""))
        if sb:
            note += f" Scratch directory for this run (read/write; use this literal path, not /tmp): {sb.scratch}"
        return note

    @staticmethod
    def _expand_phase_prompt(prompt: str, cwd: Path) -> str:
        """Expand `/spec-kitty.<cmd> ...` from spec-kitty's workflow/command markdown so `agy` gets the
        full instructions directly without needing interactive slash-command expansion."""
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
        for path in candidates:
            try:
                body = _strip_frontmatter(path.read_text())
            except OSError:
                continue
            return body.replace("$ARGUMENTS", args).strip()
        return prompt

    def _settings_payload(self, role: str, sb: Sandbox | None, cwd: Path | None) -> dict:
        raw_allow = list(self.perms.review_allowed_tools if role == "review"
                         else self.perms.design_allowed_tools if role in DESIGN
                         else self.perms.closeout_allowed_tools if role in CLOSEOUT
                         else self.perms.allowed_tools)
        if cwd:
            raw_allow += [f"Bash(git -C {cwd} {r[len('Bash(git '):]}" for r in list(raw_allow)
                          if r.startswith("Bash(git ") and r != "Bash(git *)"]
        raw_allow += [r for r in BASE_ALLOWED if r not in raw_allow]
        raw_allow.append(f"Bash({SERVICE_BIN} *)")

        allow: list[str] = []
        for r in raw_allow:
            translated = translate_bash_to_agy(r)
            if translated and translated not in allow:
                allow.append(translated)

        deny: list[str] = ["command(git push)", "command(regex:git push.*)", "command(regex:.* --push.*)"]
        if role != "merge":
            deny += ["command(spec-kitty merge)", "command(spec-kitty agent mission merge)",
                     "command(spec-kitty orchestrator-api merge-mission)"]
        ask: list[str] = []

        if sb:
            for d in sb.read_only:
                allow.append(f"read_file({d})")
            allow.append(f"write_file({sb.scratch})")
            if role == "review":
                for d in sb.read_only:
                    allow.append(f"write_file({d / 'tasks'})")
            else:
                for d in sb.read_only:
                    deny.append(f"write_file({d})")

        if role == "review":
            agent_mode = ""
            # Restrict edits inside the worktree via `ask` (soft-denied headless) unless scratch/read_only sits inside cwd.
            if cwd and not (sb and any(p == cwd or cwd in p.parents for p in [*sb.read_only, sb.scratch])):
                ask.append(f"write_file({cwd})")
        else:
            agent_mode = "auto" if self.perms.permission_mode == "auto" else "accept-edits"

        perms: dict[str, list[str]] = {"allow": allow, "deny": deny}
        if ask:
            perms["ask"] = ask
        return {"agentMode": agent_mode, "toolPermission": "request-review", "permissions": perms}

    def _common(self, role: str, sb: Sandbox | None, cwd: Path | None = None) -> list[str]:
        payload = self._settings_payload(role, sb, cwd)
        if sb:
            sb.scratch.mkdir(parents=True, exist_ok=True)
            settings_file = sb.scratch / "agy-settings.json"
            settings_file.write_text(json.dumps(payload))
            settings_arg = str(settings_file)
        else:
            settings_arg = json.dumps(payload)
        args = ["--input-format", "stream-json", "--output-format", "stream-json",
                "--disable-slash-commands", "--settings", settings_arg]
        if self.cfg.model:
            args += ["--model", self.cfg.model]
        if sb:
            for d in [*sb.read_only, sb.scratch]:
                args += ["--add-dir", str(d)]
        args += self.cfg.extra_args
        return args

    def start(self, role: str, prompt: str, cwd: Path, session_id: str | None, sb: Sandbox | None = None) -> Launch:
        body = self._expand_phase_prompt(prompt, cwd) if role in PHASE_ROLES else prompt
        full_prompt = f"<conductor-instructions>\n{self._note(role, sb)}\n</conductor-instructions>\n\n{body}"
        stdin = json.dumps({"event": "user", "message": {"content": full_prompt}}) + "\n"
        return Launch([self.cfg.binary, *self._common(role, sb, cwd)], stdin, cwd, self._env(sb),
                      display_prompt=full_prompt)

    def resume(self, role: str, prompt: str, cwd: Path, session_id: str, sb: Sandbox | None = None) -> Launch:
        stdin = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
        return Launch([self.cfg.binary, "--conversation", session_id, *self._common(role, sb, cwd)],
                      stdin, cwd, self._env(sb), display_prompt=prompt)


def adapter_for(cfg: AgentCfg, perms: Permissions) -> ClaudeAdapter | AgyAdapter:
    return AgyAdapter(cfg, perms) if cfg.kind == "agy" else ClaudeAdapter(cfg, perms)


USAGE_LIMIT = "usage_limit_reached"   # the result event's api_error when the plan limit cut a run off
_AGY_QUOTA_ERR = re.compile(r"RESOURCE_EXHAUSTED|\b429\b|too many requests|quota.*(?:exceeded|exhausted|limit)|"
                            r"(?:rate|usage)\s+limit", re.I)


def parse_session_id(log_path: Path) -> str | None:
    """Read the session/conversation id from the head of a stream-json log (needed for agy)."""
    if not log_path.exists():
        return None
    try:
        with log_path.open("rb") as fh:
            head = fh.read(32_768).decode("utf-8", "replace")
    except OSError:
        return None
    for line in head.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("event") == "init" and ev.get("conversation_id"):
            return str(ev["conversation_id"])
        if ev.get("event") == "result" and (ev.get("result") or {}).get("conversation_id"):
            return str(ev["result"]["conversation_id"])
        if ev.get("type") == "system" and ev.get("session_id"):
            return str(ev["session_id"])
    return None


def parse_result(log_path: Path) -> dict:
    """Pull cost / final message / session id out of a stream-json log (Claude or Antigravity)."""
    out: dict = {}
    if not log_path.exists():
        return out
    with log_path.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - 512_000))
        tail = fh.read().decode("utf-8", "replace")
    init_sid: str | None = None
    for line in reversed(tail.splitlines()):
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("event") == "init" and not init_sid and ev.get("conversation_id"):
            init_sid = str(ev["conversation_id"])
        elif ev.get("event") == "result" and "is_error" not in out:
            r = ev.get("result") or {}
            status = r.get("status") or ""
            err = r.get("error") or ""
            resp = r.get("response")
            denied = r.get("denied_actions") or []
            denied_names = ", ".join(str(d.get("display_name") or d.get("action") or "")
                                     for d in denied if isinstance(d, dict))
            out["cost_usd"] = None
            out["is_error"] = status != "SUCCESS"
            if err and _AGY_QUOTA_ERR.search(err):
                out["api_error"] = USAGE_LIMIT
            if r.get("conversation_id"):
                out["session_id"] = str(r["conversation_id"])
            out["text"] = resp if isinstance(resp, str) else (json.dumps(resp) if resp else "")
            fallback = f"{status} (denied: {denied_names})" if denied_names else status
            out["summary"] = (out["text"] or err or fallback or "")[:4000]
        elif ev.get("type") == "result" and "is_error" not in out:
            out["cost_usd"] = ev.get("total_cost_usd")
            out["is_error"] = ev.get("is_error")
            out["api_error"] = ev.get("api_error")
            if ev.get("session_id"):
                out["session_id"] = str(ev["session_id"])
            res = ev.get("result")
            out["text"] = res if isinstance(res, str) else (json.dumps(res) if res else "")
            out["summary"] = (out["text"] or ev.get("subtype") or "")[:4000]
            break
    if "session_id" not in out:
        sid = init_sid or parse_session_id(log_path)
        if sid:
            out["session_id"] = sid
    return out


def _render_claude_event(ev: dict) -> dict | None:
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


class StreamRenderer:
    """Stateful stream-json line renderer: coalesces Antigravity text_delta chunks per step_index."""

    def __init__(self) -> None:
        self._text_bufs: dict[int, list[str]] = {}

    def flush(self) -> list[dict]:
        out = []
        for idx in sorted(self._text_bufs):
            text = "".join(self._text_bufs[idx]).strip()
            if text:
                out.append({"kind": "text", "text": text})
        self._text_bufs.clear()
        return out

    def feed(self, line: str) -> list[dict]:
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            return [{"kind": "raw", "text": line.rstrip()}] if line.strip() else []
        if "type" in ev:
            item = _render_claude_event(ev)
            return [item] if item else []
        kind = ev.get("event")
        if kind == "init":
            init = ev.get("init") or {}
            parts = [f"session {ev.get('conversation_id')}"]
            if init.get("model"):
                parts.append(f"model {init['model']}")
            if init.get("permission_mode"):
                parts.append(f"mode {init['permission_mode']}")
            if init.get("cwd"):
                parts.append(f"cwd {init['cwd']}")
            return [{"kind": "system", "text": " · ".join(parts)}]
        if kind == "step_update":
            su = ev.get("step_update") or {}
            st = su.get("step_type")
            state = su.get("state")
            idx = su.get("step_index", 0)
            if st == "agent_response":
                delta = su.get("text_delta") or ""
                if delta:
                    self._text_bufs.setdefault(idx, []).append(delta)
                if state == "DONE":
                    text = "".join(self._text_bufs.pop(idx, [])).strip()
                    return [{"kind": "text", "text": text}] if text else []
                return []
            if st == "tool" and state in ("DONE", "ERROR"):
                ti = su.get("tool_info") or {}
                name = su.get("tool_name") or ti.get("name") or "tool"
                params = ti.get("parameters") or {}
                brief = (params.get("CommandLine") or params.get("Path") or params.get("AbsolutePath")
                         or params.get("TargetFile") or params.get("Query") or json.dumps(params)[:300])
                items = [{"kind": "tool", "text": f"{name}: {brief}"}]
                if ti.get("error"):
                    err = ti["error"]
                    msg = err.get("message") if isinstance(err, dict) else err
                    items.append({"kind": "error", "text": str(msg or "")[:1500]})
                elif ti.get("output") is not None:
                    items.append({"kind": "result", "text": str(ti["output"])[:1500]})
                return items
            return []
        if kind == "result":
            items = self.flush()
            r = ev.get("result") or {}
            u = r.get("usage") or {}
            dur = r.get("duration_seconds")
            tok = u.get("total_tokens")
            meta = [f"[{r.get('status')}]", f"{r.get('num_turns', 0)} turns"]
            if dur is not None:
                meta.append(f"{dur:.1f}s")
            if tok:
                meta.append(f"{tok} tok")
            body = r.get("response") or r.get("error") or ""
            items.append({"kind": "final", "text": f"{' · '.join(meta)}\n{body}"})
            return items
        return []


def render_event(line: str) -> dict | None:
    """Turn one stream-json line into a compact {kind, text} item for the run transcript."""
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return {"kind": "raw", "text": line.rstrip()} if line.strip() else None
    if "type" in ev:
        return _render_claude_event(ev)
    if ev.get("event") == "step_update":
        su = ev.get("step_update") or {}
        if su.get("step_type") == "agent_response" and su.get("text_delta"):
            return {"kind": "text", "text": su["text_delta"]}
    items = StreamRenderer().feed(line)
    if not items:
        return None
    return items[0] if len(items) == 1 else {"kind": "multi", "items": items}
