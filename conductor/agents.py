"""Agent CLI adapters and prompts.

claude, claude-strata and claude-maya share ClaudeAdapter: claude-strata and claude-maya are wrappers
that point Claude Code at a local model server (Strata app / Project Maya) and pass every argument through.
Antigravity CLI (`agy`) uses AgyAdapter, translating permissions, sandbox paths, phase workflows, and
stream-json events. OpenAI's Codex CLI (`codex`) uses CodexAdapter: `codex exec --json`, with the run's
sandbox expressed as a Codex permission profile and its events read from Codex's JSONL stream.

Everything framework-specific (what the agent is told, which commands it may run, how a phase's slash
command is expanded for agy) comes from the project's spec framework backend (conductor/frameworks/); an
adapter built without one is spec-kitty's, as before frameworks existed.

On spec-kitty, agents work the native spec-kitty way. The conductor runs `spec-kitty agent action implement|review`
(exactly what /spec-kitty.implement and /spec-kitty.review run) and hands the agent spec-kitty's own
prompt; the agent finishes with spec-kitty's commands (mark-status, move-task). The conductor watches
lanes, nudges, escalates and flags.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .config import AgentCfg, Permissions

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

# Codex runs every shell command in its own sandbox instead of checking it against an allowlist.
CODEX_SHELL_NOTE = (
    "Run git in another directory with `git -C <path> ...`, never `cd <path> && git ...`. "
    "Your shell commands run in Codex's sandbox: you can read files anywhere, but you can write only where this "
    "run allows it (your working directory, the scratch directory, and any directory named below). "
    "Git metadata (.git) and the conductor's own state stay read-only inside the sandbox, so "
    "`git commit`, spec-kitty commands that record or commit, and `kitty-conductor` commands fail there with a "
    "read-only error: rerun exactly that command with escalated permissions, and Codex reviews the request "
    "automatically. Never push: pushes are blocked. "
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
    merge_stderr: bool = False   # a plain command (the check gate): stderr goes into the run log too


@dataclass
class Sandbox:
    """What a run may touch besides its worktree."""
    read_only: list[Path]     # e.g. the mission's kitty-specs dir, the conductor's review records: Edit/Write denied
    scratch: Path             # per-run $TMPDIR, read/write
    writable: list[Path] = field(default_factory=list)   # extra dirs a reviewer may write (OpenSpec feedback)


def _default_framework():
    from .frameworks.spec_kitty import SpecKittyFramework
    return SpecKittyFramework()


def _configured_allow(perms: Permissions, fw, role: str) -> list[str]:
    group = fw.role_group(role)
    rules = (perms.review_allowed_tools if group == "review" else perms.design_allowed_tools if group == "design"
             else perms.closeout_allowed_tools if group == "closeout" else perms.allowed_tools)
    return fw.filter_allowed(list(rules))


class ClaudeAdapter:
    def __init__(self, cfg: AgentCfg, perms: Permissions, framework=None):
        self.cfg = cfg
        self.perms = perms
        self.fw = framework or _default_framework()

    def _common(self, role: str, sb: Sandbox | None, cwd: Path | None = None) -> list[str]:
        note = self.fw.system_note(role, SHELL_NOTE, SERVICE_BIN)
        if sb:
            note += f" Scratch directory for this run (read/write; use this literal path, not /tmp): {sb.scratch}"
        # Reviewers run in default mode: any edit not explicitly allowed below is refused (no human to ask).
        mode = "default" if role == "review" else self.perms.permission_mode
        args = ["--output-format", "stream-json", "--verbose", "--permission-mode", mode,
                "--append-system-prompt", note]
        if self.cfg.model:
            args += ["--model", self.cfg.model]
        args += self.cfg.extra_args
        allow = _configured_allow(self.perms, self.fw, role)
        if cwd:  # agents follow SHELL_NOTE and write `git -C <their own dir> diff ...`: same command, same rule
            allow += [f"Bash(git -C {cwd} {r[len('Bash(git '):]}" for r in list(allow)
                      if r.startswith("Bash(git ") and r != "Bash(git *)"]
        allow += [r for r in self.fw.base_allowed(role) if r not in allow]
        allow.append(f"Bash({SERVICE_BIN} *)")
        deny: list[str] = ["NotebookEdit"] if role == "review" else []
        # Nothing the conductor starts ever publishes: no pushes, and only the merge phase merges.
        deny += ["Bash(git push*)", "Bash(* --push*)"]
        deny += self.fw.deny_rules(role)
        if sb:  # "//" = absolute path in Claude Code permission rules
            for d in [*sb.read_only, *sb.writable, sb.scratch]:
                args += ["--add-dir", str(d)]
            if role == "review":
                # Claude Code checks every file write against Edit(path) rules: a path-scoped Write(path) allow
                # rule is ignored, which refused the reviewer's feedback file.
                allow += self.fw.review_write_rules(sb)
                allow += [f"Edit(/{sb.scratch}/**)"]
            else:  # phases write their mission docs through the framework (they aren't in read_only)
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


class AgyAdapter:
    """Adapter for Google Antigravity CLI (`agy`)."""

    def __init__(self, cfg: AgentCfg, perms: Permissions, framework=None):
        self.cfg = cfg
        self.perms = perms
        self.fw = framework or _default_framework()

    @staticmethod
    def _env(sb: Sandbox | None) -> dict[str, str] | None:
        return ClaudeAdapter._env(sb)

    def _note(self, role: str, sb: Sandbox | None) -> str:
        note = self.fw.system_note(role, AGY_SHELL_NOTE, SERVICE_BIN)
        if sb:
            note += f" Scratch directory for this run (read/write; use this literal path, not /tmp): {sb.scratch}"
        return note

    @staticmethod
    def _expand_phase_prompt(prompt: str, cwd: Path) -> str:
        """spec-kitty's `/spec-kitty.<cmd>` expansion (kept for callers from before frameworks existed)."""
        return _default_framework().expand_slash_command(prompt, cwd)

    def _settings_payload(self, role: str, sb: Sandbox | None, cwd: Path | None) -> dict:
        raw_allow = _configured_allow(self.perms, self.fw, role)
        if cwd:
            raw_allow += [f"Bash(git -C {cwd} {r[len('Bash(git '):]}" for r in list(raw_allow)
                          if r.startswith("Bash(git ") and r != "Bash(git *)"]
        raw_allow += [r for r in self.fw.base_allowed(role) if r not in raw_allow]
        raw_allow.append(f"Bash({SERVICE_BIN} *)")

        allow: list[str] = []
        for r in raw_allow:
            translated = translate_bash_to_agy(r)
            if translated and translated not in allow:
                allow.append(translated)

        deny: list[str] = ["command(git push)", "command(regex:git push.*)", "command(regex:.* --push.*)"]
        deny += self.fw.agy_deny_rules(role)
        ask: list[str] = []

        if sb:
            for d in sb.read_only:
                allow.append(f"read_file({d})")
            for d in sb.writable:
                allow.append(f"read_file({d})")
            allow.append(f"write_file({sb.scratch})")
            if role == "review":
                allow += self.fw.agy_review_write(sb)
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
            for d in [*sb.read_only, *sb.writable, sb.scratch]:
                args += ["--add-dir", str(d)]
        args += self.cfg.extra_args
        return args

    def start(self, role: str, prompt: str, cwd: Path, session_id: str | None, sb: Sandbox | None = None) -> Launch:
        body = self.fw.expand_slash_command(prompt, cwd) if self.fw.is_phase(role) else prompt
        full_prompt = f"<conductor-instructions>\n{self._note(role, sb)}\n</conductor-instructions>\n\n{body}"
        stdin = json.dumps({"event": "user", "message": {"content": full_prompt}}) + "\n"
        return Launch([self.cfg.binary, *self._common(role, sb, cwd)], stdin, cwd, self._env(sb),
                      display_prompt=full_prompt)

    def resume(self, role: str, prompt: str, cwd: Path, session_id: str, sb: Sandbox | None = None) -> Launch:
        stdin = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
        return Launch([self.cfg.binary, "--conversation", session_id, *self._common(role, sb, cwd)],
                      stdin, cwd, self._env(sb), display_prompt=prompt)


def toml_str(value: str) -> str:
    """A TOML basic string (for `codex -c key=value`): JSON's escapes are valid TOML ones; DEL must be escaped."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def toml_table(items: dict[str, str]) -> str:
    return "{" + ", ".join(f"{toml_str(k)} = {toml_str(v)}" for k, v in items.items()) + "}"


CODEX_PROFILE = "kitty-conductor"
# The shared notes and prompts are written for agents with an allowlist and a Write tool; Codex has neither.
_ALLOWLIST_NOTE = re.compile(r"Prefer simple commands: each part of a compound command \(;, &&, \|\) must be on the "
                             r"allowlist, and commands that write through \$VARIABLES are refused\. ")


def codex_wording(text: str) -> str:
    return _ALLOWLIST_NOTE.sub("", text).replace("with the Write tool", "with a file edit")

# Every `git push` the agent runs is rewritten to this URL scheme, which git has no helper for, so it fails.
# (Codex has no per-run command rules; fetches are unaffected.)
CODEX_NO_PUSH = "kitty-conductor-blocks-git-push://blocked/"


def _sq(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _remote_urls(cwd: Path) -> tuple[list[str], list[str]]:
    """The fetch URLs (remotes' and submodules') and the remotes' pushurls, as git config has them."""
    try:
        out = subprocess.run(["git", "-C", str(cwd), "config", "--get-regexp",
                              r"^(remote\..*\.(url|pushurl)|submodule\..*\.url)$"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return [], []
    urls: list[str] = []
    push: list[str] = []
    for line in out.splitlines():
        key, _, value = line.partition(" ")
        if value:
            (push if key.endswith(".pushurl") else urls).append(value)
    return urls, push


def git_push_guard(base: dict[str, str], cwd: Path | None = None) -> dict[str, str]:
    """GIT_CONFIG_PARAMETERS (git's own `-c` channel, added to what the environment already has) that make every
    push fail: any URL, and each remote's own URL, is rewritten to CODEX_NO_PUSH. Git picks the longest
    matching pushInsteadOf, so a rule for the full remote URL beats a user's shorter one; a remote with its own
    pushurl ignores pushInsteadOf, so that pushurl is rewritten with insteadOf, a prefix rule that applies to
    fetches too: left out when the pushurl is the start of a fetch URL, which it would block."""
    urls, push = _remote_urls(cwd) if cwd else ([], [])
    rules = [("pushinsteadof", "")] + [("pushinsteadof", u) for u in dict.fromkeys(urls)]
    rules += [("insteadof", u) for u in dict.fromkeys(push) if not any(f.startswith(u) for f in urls)]
    params = " ".join(f"{_sq(f'url.{CODEX_NO_PUSH}.{kind}')}={_sq(u)}" for kind, u in rules)
    prev = (base.get("GIT_CONFIG_PARAMETERS") or "").strip()
    return {"GIT_CONFIG_PARAMETERS": f"{prev} {params}" if prev else params}


class CodexAdapter:
    """Adapter for OpenAI's Codex CLI (`codex exec --json`).

    Codex has no tool allowlist: every shell command runs in its sandbox. The run's sandbox becomes a Codex
    permission profile: everything readable, writable only where the run may write (the worktree, for reviewers'
    builds and tests too; the scratch dir; a reviewer's feedback dirs; mission docs stay read-only). Codex keeps .git read-only in every
    writable root, so commits (and the spec-kitty commands that commit) ask for escalation, which Codex's own
    automatic reviewer approves or refuses (approval_policy on-request, approvals_reviewer auto_review): there
    is no human to ask. Network follows the conductor's policy.network_mode."""

    def __init__(self, cfg: AgentCfg, perms: Permissions, framework=None, network: bool = True):
        self.cfg = cfg
        self.perms = perms
        self.fw = framework or _default_framework()
        self.network = network

    @staticmethod
    def _env(sb: Sandbox | None, guard: dict[str, str]) -> dict[str, str]:
        return {**(ClaudeAdapter._env(sb) or {}), **guard}

    def _writable(self, role: str, sb: Sandbox | None, cwd: Path) -> list[Path]:
        dirs: list[Path] = [cwd]  # reviewers too: their builds and tests write output and caches there
        if sb:
            dirs += [sb.scratch, *sb.writable]
            if role == "review":
                dirs += self.fw.codex_review_write(sb)
        out: list[Path] = []
        for d in dirs:
            if d not in out:
                out.append(d)
        return out

    def _note(self, role: str, sb: Sandbox | None, cwd: Path) -> str:
        note = codex_wording(self.fw.system_note(role, CODEX_SHELL_NOTE, SERVICE_BIN))
        if sb:
            note += f" Scratch directory for this run (read/write; use this literal path, not /tmp): {sb.scratch}"
        writable = [d for d in self._writable(role, sb, cwd) if d != cwd and (not sb or d != sb.scratch)]
        if writable:
            note += " Other directories you may write: " + ", ".join(str(d) for d in writable) + "."
        if role == "review":
            note += (f" As the reviewer, run the builds and tests you need in your working directory ({cwd}), "
                     "but don't edit the code under review: put what needs changing in your feedback.")
        return note

    def _config(self, role: str, sb: Sandbox | None, cwd: Path, guard: dict[str, str]) -> list[str]:
        fs: dict[str, str] = {"/": "read"}
        for d in self._writable(role, sb, cwd):
            fs[str(d)] = "write"
        if sb:  # mission docs change only through the framework's own commands (a reviewer's feedback dir aside)
            for d in sb.read_only:
                fs.setdefault(str(d), "read")
        prof = f"permissions.{CODEX_PROFILE}"
        args = ["-c", f"default_permissions={toml_str(CODEX_PROFILE)}",
                "-c", f"{prof}.filesystem={toml_table(fs)}",
                "-c", f"{prof}.network.enabled={'true' if self.network else 'false'}",
                "-c", 'approval_policy="on-request"', "-c", 'approvals_reviewer="auto_review"',
                "-c", f"developer_instructions={toml_str(self._note(role, sb, cwd))}"]
        # Codex's shell_environment_policy can drop inherited variables (`inherit = "core"`, excludes): set the
        # push guard explicitly too, so it reaches every command whatever the user's Codex config says.
        for name, value in guard.items():
            args += ["-c", f"shell_environment_policy.set.{name}={toml_str(value)}"]
        return args

    def start(self, role: str, prompt: str, cwd: Path, session_id: str | None, sb: Sandbox | None = None) -> Launch:
        body = codex_wording(self.fw.expand_slash_command(prompt, cwd, agent="codex") if self.fw.is_phase(role)
                             else prompt)
        guard = git_push_guard(os.environ, cwd)
        argv = [self.cfg.binary, "exec", "--json", "--cd", str(cwd), *self._config(role, sb, cwd, guard)]
        if self.cfg.model:
            argv += ["--model", self.cfg.model]
        argv += [*self.cfg.extra_args, "-"]  # "-": the prompt comes on stdin
        display = f"<conductor-instructions>\n{self._note(role, sb, cwd)}\n</conductor-instructions>\n\n{body}"
        return Launch(argv, body, cwd, self._env(sb, guard), display_prompt=display)

    def resume(self, role: str, prompt: str, cwd: Path, session_id: str, sb: Sandbox | None = None) -> Launch:
        # The sandbox's -c options go before `resume` (codex exec applies them to the resumed session); `--json`
        # and `--model` are options of `codex exec resume` itself (checked against Codex CLI 0.177).
        guard = git_push_guard(os.environ, cwd)
        argv = [self.cfg.binary, "exec", "--cd", str(cwd), *self._config(role, sb, cwd, guard), *self.cfg.extra_args,
                "resume", "--json"]
        if self.cfg.model:
            argv += ["--model", self.cfg.model]
        argv += [session_id, "-"]
        prompt = codex_wording(prompt)
        return Launch(argv, prompt, cwd, self._env(sb, guard), display_prompt=prompt)


def adapter_for(cfg: AgentCfg, perms: Permissions, framework=None,
                network: bool = True) -> ClaudeAdapter | AgyAdapter | CodexAdapter:
    """The agent's adapter for a project's spec framework (spec-kitty when none is given). `network` is the
    conductor's policy.network_mode, which only Codex's own sandbox enforces."""
    if cfg.kind == "codex":
        return CodexAdapter(cfg, perms, framework, network)
    return AgyAdapter(cfg, perms, framework) if cfg.kind == "agy" else ClaudeAdapter(cfg, perms, framework)


USAGE_LIMIT = "usage_limit_reached"   # the result event's api_error when the plan limit cut a run off
_AGY_QUOTA_ERR = re.compile(r"RESOURCE_EXHAUSTED|\b429\b|too many requests|quota.*(?:exceeded|exhausted|limit)|"
                            r"(?:rate|usage)\s+limit", re.I)
# Codex: "You've hit your usage limit ...", "Quota exceeded. Check your plan ...", 429s once retries run out.
_CODEX_QUOTA_ERR = _AGY_QUOTA_ERR
_CODEX_LINE = re.compile(r'"type":\s*"(?:thread|turn|item)\.')
CODEX_EVENT_TYPES = {"thread.started", "turn.started", "turn.completed", "turn.failed", "item.started",
                     "item.updated", "item.completed", "error"}


def _codex_error_text(ev: dict) -> str:
    if ev.get("type") == "turn.failed":
        err = ev.get("error")
        return str((err or {}).get("message") or "") if isinstance(err, dict) else str(err or "")
    return str(ev.get("message") or "")


def _codex_transient(msg: str) -> bool:
    """Codex reports its own stream retries as error events ("Reconnecting... 2/5"); the turn goes on."""
    return msg.lstrip().lower().startswith("reconnecting")


def parse_codex_result(lines: list[str]) -> dict | None:
    """The outcome of a `codex exec --json` run from its log lines (oldest first); None if none are Codex's."""
    out: dict = {}
    seen = False
    text = ""
    tokens: dict = {}
    last_end: str | None = None    # "completed" | "failed"
    errors: list[str] = []         # fatal error messages since the last turn started
    fail_msg = ""                  # the turn.failed message, which names what ended the turn
    for line in lines:
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict) or ev.get("type") not in CODEX_EVENT_TYPES:
            continue
        t = ev["type"]
        seen = True
        if t == "thread.started" and ev.get("thread_id"):
            out["session_id"] = str(ev["thread_id"])
        elif t == "turn.started":
            last_end, errors, text, fail_msg = None, [], "", ""
        elif t == "item.completed":
            item = ev.get("item") or {}
            if item.get("type") == "agent_message" and str(item.get("text") or "").strip():
                text = str(item["text"])
        elif t == "turn.completed":
            last_end, tokens = "completed", ev.get("usage") or {}
        elif t == "turn.failed":
            last_end = "failed"
            fail_msg = _codex_error_text(ev) or "turn failed"
            errors.append(fail_msg)
        elif t == "error":
            msg = _codex_error_text(ev)
            if msg and not _codex_transient(msg):
                errors.append(msg)
    if not seen:
        return None
    failed = last_end == "failed" or (last_end is None and bool(errors))
    out["cost_usd"] = None
    if last_end is not None or errors:
        out["is_error"] = failed
    err = "\n".join(dict.fromkeys(errors))  # Codex repeats the final error in turn.failed
    # Like usage.from_log: a failed turn is a quota cut only if its turn.failed says so (an earlier error in the
    # turn may have been retried past); a run killed mid-turn goes by its last error.
    quota_text = fail_msg if last_end == "failed" else (errors[-1] if errors else "")
    if failed and _CODEX_QUOTA_ERR.search(quota_text):
        out["api_error"] = USAGE_LIMIT
    out["text"] = text
    out["summary"] = (text if not failed else (err or text) or "turn failed")[:4000]
    if tokens:
        out["tokens"] = tokens
    return out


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
        if not isinstance(ev, dict):
            continue
        if ev.get("event") == "init" and ev.get("conversation_id"):
            return str(ev["conversation_id"])
        if ev.get("event") == "result" and (ev.get("result") or {}).get("conversation_id"):
            return str(ev["result"]["conversation_id"])
        if ev.get("type") == "system" and ev.get("session_id"):
            return str(ev["session_id"])
        if ev.get("type") == "thread.started" and ev.get("thread_id"):
            return str(ev["thread_id"])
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
    if _CODEX_LINE.search(tail):
        codex = parse_codex_result(tail.splitlines())
        if codex is not None:
            if "session_id" not in codex:
                sid = parse_session_id(log_path)
                if sid:
                    codex["session_id"] = sid
            return codex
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


def _codex_tokens(usage: dict) -> str:
    parts = []
    for key, label in (("input_tokens", "in"), ("cached_input_tokens", "cached"), ("output_tokens", "out"),
                       ("reasoning_output_tokens", "reasoning")):
        if usage.get(key):
            parts.append(f"{label} {usage[key]}")
    return " · ".join(parts)


def _render_codex_event(ev: dict) -> list[dict]:
    """One `codex exec --json` event as transcript items (empty for events the transcript skips)."""
    t = ev.get("type")
    if t == "thread.started":
        return [{"kind": "system", "text": f"session {ev.get('thread_id')}"}]
    if t == "item.completed":
        item = ev.get("item") or {}
        it = item.get("type")
        if it == "agent_message" and str(item.get("text") or "").strip():
            return [{"kind": "text", "text": str(item["text"])}]
        if it == "command_execution":
            items = [{"kind": "tool", "text": f"shell: {item.get('command') or ''}"}]
            output = str(item.get("aggregated_output") or "")
            code = item.get("exit_code")
            status = item.get("status")
            failed = status in ("failed", "declined") or (code not in (None, 0))
            if output or failed:
                tail = (f"\n[exit {code}]" if code is not None else f"\n[{status}]") if failed else ""
                items.append({"kind": "error" if failed else "result", "text": (output[:1500] + tail).strip()})
            return items
        if it == "file_change":
            paths = ", ".join(f"{c.get('kind', 'update')} {c.get('path')}" for c in item.get("changes") or []
                              if isinstance(c, dict))
            return [{"kind": "tool", "text": f"edit: {paths or json.dumps(item)[:300]}"}]
        if it == "mcp_tool_call":
            return [{"kind": "tool", "text": f"mcp {item.get('server')}.{item.get('tool')}"}]
        if it == "web_search":
            return [{"kind": "tool", "text": f"web search: {item.get('query') or ''}"}]
        if it == "error" and item.get("message"):
            return [{"kind": "error", "text": str(item["message"])[:1500]}]
        return []
    if t == "turn.completed":
        meta = _codex_tokens(ev.get("usage") or {})
        return [{"kind": "final", "text": "[turn completed]" + (f" · {meta}" if meta else "")}]
    if t == "turn.failed":
        return [{"kind": "final", "text": f"[turn failed]\n{_codex_error_text(ev)}"}]
    if t == "error":
        return [{"kind": "error", "text": _codex_error_text(ev)[:1500]}]
    return []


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
        if not isinstance(ev, dict):  # a plain command's output (a check run) can print `42` or `true`
            return [{"kind": "raw", "text": line.rstrip()}]
        if ev.get("type") in CODEX_EVENT_TYPES:
            return _render_codex_event(ev)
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
    if not isinstance(ev, dict):  # a plain command's output (a check run) can print `42` or `true`
        return {"kind": "raw", "text": line.rstrip()}
    if ev.get("type") in CODEX_EVENT_TYPES:
        items = _render_codex_event(ev)
        return None if not items else items[0] if len(items) == 1 else {"kind": "multi", "items": items}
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
