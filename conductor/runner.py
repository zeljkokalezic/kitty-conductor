"""Start, watch and stop agent processes. Each run writes stream-json to <data>/runs/<id>.jsonl.

A check run (the test gate) is a plain shell command, not an agent: its log is the command's own output
(stdout and stderr), its outcome is the exit code, and it has its own timeout (`meta.timeout_min`)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path

from .agents import USAGE_LIMIT, Launch, parse_result
from .state import State

CODEX_TOOL_ITEMS = {"command_execution", "file_change", "mcp_tool_call", "web_search"}
EMPTY_OUTPUT = ("agent ended with an empty turn: exit 0 but no final message and no tool call "
                "(the model ended its turn after thinking; nudge to retry)")


class Runner:
    def __init__(self, state: State, data_dir: Path):
        self.state = state
        self.runs_dir = data_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._procs: dict[int, subprocess.Popen] = {}

    def log_path(self, run_id: int) -> Path:
        return self.runs_dir / f"{run_id}.jsonl"

    def start(self, run_id: int, launch: Launch) -> int:
        log = self.log_path(run_id)
        prompt = self.runs_dir / f"{run_id}.prompt.md"
        prompt.write_text(launch.display_prompt or launch.stdin)  # kept for the run view
        stdin_path = prompt
        if launch.display_prompt is not None:
            stdin_path = self.runs_dir / f"{run_id}.stdin"
            stdin_path.write_text(launch.stdin)
        env = dict(os.environ, KITTY_CONDUCTOR_RUN=str(run_id), **(launch.env or {}))
        with stdin_path.open("rb") as inp, log.open("ab") as out, \
                (self.runs_dir / f"{run_id}.stderr.log").open("ab") as err:
            proc = subprocess.Popen(
                launch.argv, cwd=launch.cwd, stdin=inp, stdout=out,
                stderr=subprocess.STDOUT if launch.merge_stderr else err,
                env=env, start_new_session=True,  # own process group, so stop() kills children too
            )
        self._procs[run_id] = proc
        self.state.update_run(run_id, pid=proc.pid, log_path=str(log), cmd=launch.argv)
        return proc.pid

    def reap(self, timeout_min: int) -> list[int]:
        """Finish bookkeeping for exited runs; kill runs over the timeout. Returns ended run ids."""
        ended = []
        for run in self.state.runs(active=True):
            proc = self._procs.get(run.id)
            limit = (run.info.get("timeout_min") if run.is_check else None) or timeout_min
            if proc is None:
                # Started by a previous conductor process: we can't wait() on it, only check the pid.
                if run.pid and _alive(run.pid):
                    if run.duration > limit * 60:
                        self._timeout(run)
                        ended.append(run.id)
                    continue
                if run.is_check:  # its exit code went with the old conductor: run the check again
                    self._finish_check(run.id, None, "lost", "the conductor restarted while the check ran")
                    ended.append(run.id)
                    continue
                # It ran to the end if its log has a result event (adopted across a conductor restart).
                ended_ok = "is_error" in parse_result(self.log_path(run.id))
                self._finish(run.id, None, "succeeded" if ended_ok else "lost",
                             None if ended_ok else self._empty_error(run.id))
                ended.append(run.id)
                continue
            code = proc.poll()
            if code is None:
                if run.duration > limit * 60:
                    self._timeout(run)
                    ended.append(run.id)
                continue
            self._procs.pop(run.id, None)
            if run.is_check:
                self._finish_check(run.id, code, "succeeded" if code == 0 else "failed",
                                   None if code == 0 else f"exit {code}")
            elif code == 0:
                empty = self._empty_error(run.id)
                self._finish(run.id, code, "failed" if empty else "succeeded", empty)
            else:
                self._finish(run.id, code, "failed")
            ended.append(run.id)
        return ended

    def _timeout(self, run) -> None:
        """A run over its time limit is stopped. An agent run counts as killed; a check that never finished
        counts as failed (its output so far goes back to the implementer like any other failure)."""
        if run.is_check:
            self.stop(run.id, reason=f"timed out after {run.info.get('timeout_min')} min", status="failed")
        else:
            self.stop(run.id, reason="timeout")

    def output_tail(self, run_id: int, limit: int = 6000) -> str:
        """The end of a plain command's output (a check run's log), for its summary and the fix prompt."""
        log = self.log_path(run_id)
        try:
            with log.open("rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - limit))
                text = fh.read().decode("utf-8", "replace")
        except OSError:
            return ""
        if size > limit:  # start at a line boundary
            text = "…" + text.split("\n", 1)[-1]
        return text.strip()

    def _finish_check(self, run_id: int, code: int | None, status: str, error: str | None = None) -> None:
        self.state.update_run(run_id, status=status, exit_code=code, ended_at=time.time(),
                              summary=self.output_tail(run_id) or None, error=error)

    def _empty_error(self, run_id: int) -> str | None:
        """None if the agent's run log delivered something; the empty-run error string otherwise.

        A run whose agent exited 0 but produced neither a final message nor a tool call: seen with
        local-model endpoints (Strata/Maya), where the model thinks for minutes and ends the turn with
        nothing. The exit code alone would record it as a success; the log tail says what was delivered.
        A non-empty `result` event (the agent's final message) counts as output. Only called for runs
        that already ended, so a missing log is just as empty as an empty one."""
        log = self.log_path(run_id)
        try:
            size = log.stat().st_size
        except OSError:
            size = 0
        if size == 0:
            return EMPTY_OUTPUT
        res = parse_result(log)
        if (res.get("text") or "").strip():
            return None
        with log.open("rb") as fh:
            fh.seek(max(0, size - 512_000))
            tail = fh.read().decode("utf-8", "replace")
        for line in reversed(tail.splitlines()):
            if '"tool_use"' not in line and "item.completed" not in line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "assistant":
                return None
            if ev.get("type") == "item.completed" and (ev.get("item") or {}).get("type") in CODEX_TOOL_ITEMS:
                return None  # Codex ran a command or changed a file
        return EMPTY_OUTPUT

    def _finish(self, run_id: int, code: int | None, status: str, error: str | None = None) -> None:
        res = parse_result(self.log_path(run_id))
        if status == "succeeded" and res.get("is_error"):
            status = "failed"
        if res.get("api_error") == USAGE_LIMIT and not error:
            error = USAGE_LIMIT  # Run.hit_limit: the scheduler holds such a run and resumes it when quota returns
        if status == "failed" and not error:
            err_log = self.runs_dir / f"{run_id}.stderr.log"
            if err_log.exists():
                error = err_log.read_text(errors="replace")[-2000:] or None
        extra: dict = {}
        if res.get("session_id"):
            extra["session_id"] = res["session_id"]
        self.state.update_run(run_id, status=status, exit_code=code, ended_at=time.time(),
                              cost_usd=res.get("cost_usd"), summary=res.get("summary"), error=error, **extra)

    def stop(self, run_id: int, reason: str = "stopped by user", status: str = "killed") -> None:
        run = self.state.run(run_id)
        if not run or not run.active:
            return
        if run.pid:
            try:
                os.killpg(run.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            proc = self._procs.pop(run_id, None)
            if proc:
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(run.pid, signal.SIGKILL)
        if run.is_check:
            self._finish_check(run_id, None, status, reason)
        else:
            self._finish(run_id, None, status, error=reason)

    def active_count(self, agent: str) -> int:
        return sum(1 for r in self.state.runs(active=True) if r.agent == agent)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
