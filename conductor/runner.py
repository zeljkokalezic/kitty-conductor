"""Start, watch and stop agent processes. Each run writes stream-json to <data>/runs/<id>.jsonl."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

from .agents import USAGE_LIMIT, Launch, parse_result
from .state import State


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
                launch.argv, cwd=launch.cwd, stdin=inp, stdout=out, stderr=err,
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
            if proc is None:
                # Started by a previous conductor process: we can't wait() on it, only check the pid.
                if run.pid and _alive(run.pid):
                    if run.duration > timeout_min * 60:
                        self.stop(run.id, reason="timeout")
                        ended.append(run.id)
                    continue
                # It ran to the end if its log has a result event (adopted across a conductor restart).
                ended_ok = "is_error" in parse_result(self.log_path(run.id))
                self._finish(run.id, None, "succeeded" if ended_ok else "lost")
                ended.append(run.id)
                continue
            code = proc.poll()
            if code is None:
                if run.duration > timeout_min * 60:
                    self.stop(run.id, reason="timeout")
                    ended.append(run.id)
                continue
            self._procs.pop(run.id, None)
            self._finish(run.id, code, "succeeded" if code == 0 else "failed")
            ended.append(run.id)
        return ended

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

    def stop(self, run_id: int, reason: str = "stopped by user") -> None:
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
        self._finish(run_id, None, "killed", error=reason)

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
