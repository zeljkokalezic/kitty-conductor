"""Long-running processes (dev servers, benchmarks) started on an agent's behalf.

A headless agent session can't keep a process alive: `claude -p` waits for background work and kills it
when it exits. So an agent asks the conductor instead (`kitty-conductor service start -- npm run dev`).
The conductor runs the command detached in the WP's worktree, logs it, and shows it on the dashboard
with its URL and a Stop button. Only commands matching `permissions.service_commands` are allowed, so
this is not a way around the agent's allowlist.
"""

from __future__ import annotations

import fnmatch
import os
import re
import shlex
import signal
import subprocess
import time
from pathlib import Path

from .state import State

_URL = re.compile(r"https?://(?:localhost|127\.0\.0\.1|\[::1\]|0\.0\.0\.0)(?::\d+)?[^\s\"'<>]*")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def allowed(cmd: str, patterns: list[str]) -> bool:
    """The whole command must match one pattern; shell metacharacters are refused outright."""
    if re.search(r"[;&|`$<>\n]", cmd):
        return False
    return any(fnmatch.fnmatchcase(cmd.strip(), p) for p in patterns)


def alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie (exited child we haven't waited on) is not alive
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except OSError:
        return True


def find_url(log_path: str | Path, limit: int = 200_000) -> str | None:
    try:
        text = Path(log_path).read_text(errors="replace")[:limit]
    except OSError:
        return None
    m = _URL.search(_ANSI.sub("", text))
    if not m:
        return None
    return re.sub(r"//(?:0\.0\.0\.0|\[::\])", "//localhost", m.group(0).rstrip(".,)"))


def tail(log_path: str | Path, lines: int = 40) -> str:
    try:
        with Path(log_path).open("rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 64_000))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(_ANSI.sub("", text).splitlines()[-lines:])


class Services:
    def __init__(self, state: State, data_dir: Path):
        self.state = state
        self.dir = data_dir / "services"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._procs: dict[int, subprocess.Popen] = {}

    def start(self, *, project: str, mission: str, wp: str, run_id: int | None, cmd: str, cwd: str,
              name: str | None = None) -> dict:
        sid = self.state.add_service(project=project, mission=mission, wp=wp, run_id=run_id,
                                     name=name or cmd.split()[-1], cmd=cmd, cwd=cwd)
        log = self.dir / f"{sid}.log"
        with log.open("ab") as out:
            proc = subprocess.Popen(shlex.split(cmd), cwd=cwd, stdout=out, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, start_new_session=True,
                                    env=dict(os.environ, FORCE_COLOR="0", BROWSER="none", PYTHONUNBUFFERED="1"))
        self._procs[sid] = proc
        self.state.update_service(sid, pid=proc.pid, log_path=str(log))
        return self.state.service(sid)

    def stop(self, sid: int) -> None:
        svc = self.state.service(sid)
        if not svc or svc["status"] != "running":
            return
        if alive(svc["pid"]):
            try:
                os.killpg(svc["pid"], signal.SIGTERM)
            except ProcessLookupError:
                pass
            for _ in range(20):
                if not alive(svc["pid"]):
                    break
                time.sleep(0.1)
            else:
                try:
                    os.killpg(svc["pid"], signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self._reap_one(sid)
        self.state.update_service(sid, status="stopped", ended_at=time.time())

    def _reap_one(self, sid: int) -> int | None:
        proc = self._procs.pop(sid, None)
        return proc.poll() if proc else None

    def refresh(self) -> None:
        """Mark exited services and pick up their URL once it appears in the log."""
        for svc in self.state.services(running=True, limit=200):
            proc = self._procs.get(svc["id"])
            if proc is not None and proc.poll() is not None or proc is None and not alive(svc["pid"]):
                self._procs.pop(svc["id"], None)
                self.state.update_service(svc["id"], status="exited", ended_at=time.time())
            elif not svc["url"] and svc["log_path"]:
                url = find_url(svc["log_path"])
                if url:
                    self.state.update_service(svc["id"], url=url)

    def stop_for_wp(self, project: str, mission: str, wp: str) -> int:
        running = self.state.services(project=project, mission=mission, wp=wp, running=True)
        for svc in running:
            self.stop(svc["id"])
        return len(running)
