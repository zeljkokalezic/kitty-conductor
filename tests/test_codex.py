"""OpenAI Codex CLI (`codex exec --json`) as an agent. Nothing here needs Codex installed: the logs under
fixtures/codex were written by the real CLI, and the runner and usage tests drive small stand-in scripts."""

import json
import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conductor import usage
from conductor.agents import (
    CODEX_NO_PUSH,
    CODEX_PROFILE,
    USAGE_LIMIT,
    CodexAdapter,
    Sandbox,
    StreamRenderer,
    adapter_for,
    git_push_guard,
    parse_result,
    parse_session_id,
    render_event,
    toml_str,
    toml_table,
)
from conductor.config import AgentCfg, Config, Permissions, Policy, ProjectCfg, Routing
from conductor.frameworks.openspec import OpenSpecFramework
from conductor.health import Health
from conductor.runner import Runner
from conductor.state import State
from conductor.web.app import create_app

FIXTURES = Path(__file__).parent / "fixtures" / "codex"


def _config(argv: list[str]) -> dict:
    """The `-c key=value` overrides of an argv, parsed the way Codex parses them (as TOML)."""
    merged: dict = {}
    for i, a in enumerate(argv):
        if a == "-c":
            for k, v in tomllib.loads(argv[i + 1]).items():
                if isinstance(v, dict) and isinstance(merged.get(k), dict):
                    _deep_merge(merged[k], v)
                else:
                    merged[k] = v
    return merged


def _deep_merge(dst: dict, src: dict) -> None:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _deep_merge(dst[k], v)
        else:
            dst[k] = v


def test_agent_cfg_infers_codex(tmp_path):
    cx = AgentCfg(binary="codex")
    assert cx.kind == "codex" and cx.kitty_agent == "codex"
    assert AgentCfg(binary="/opt/bin/codex").kind == "codex"
    assert AgentCfg(binary="my-codex-wrapper", adapter="codex").kind == "codex"
    (tmp_path / ".kittify").mkdir()
    cfg = Config(projects=[ProjectCfg(path=tmp_path)],
                 agents={"claude": AgentCfg(binary="claude", fallback="codex"), "codex": AgentCfg(binary="codex")},
                 routing=Routing(implement="codex", review="claude"))
    assert cfg.agents["claude"].fallback == "codex"


def test_toml_helpers_quote_anything():
    tricky = 'quote " backslash \\ newline \n tab \t del \x7f ünïcode'
    assert tomllib.loads(f"v = {toml_str(tricky)}")["v"] == tricky
    table = {"/": "read", "/a dir/with \"quotes\"": "write"}
    assert tomllib.loads(f"t = {toml_table(table)}")["t"] == table


def _git(cwd, *args, env=None):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env)


def test_git_push_guard_blocks_pushes_but_not_fetches(tmp_path):
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG")}
    clean.update(HOME=str(tmp_path), GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                 GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    remote, other, repo = tmp_path / "remote.git", tmp_path / "other.git", tmp_path / "repo"
    for bare in (remote, other):
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, env=clean)
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=clean)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "x", env=clean)
    _git(repo, "remote", "add", "origin", str(remote), env=clean)
    assert _git(repo, "push", "-q", "origin", "HEAD:seed", env=clean).returncode == 0

    def pushes(branch):
        env = {**clean, **git_push_guard(clean, repo)}
        assert _git(repo, "fetch", "-q", "origin", env=env).returncode == 0
        return _git(repo, "push", "-q", "origin", f"HEAD:{branch}", env=env).returncode == 0

    assert not pushes("plain")
    # The user's own push rewrite for a shorter prefix loses to the guard's rule for the full remote URL.
    _git(repo, "config", f"url.{tmp_path}/.pushInsteadOf", f"{tmp_path}/", env=clean)
    assert not pushes("user-rule")
    _git(repo, "config", "--unset", f"url.{tmp_path}/.pushInsteadOf", env=clean)
    # A remote with its own pushurl ignores pushInsteadOf; the guard rewrites that pushurl instead.
    _git(repo, "config", "remote.origin.pushurl", str(other), env=clean)
    assert not pushes("pushurl")
    assert _git(other, "branch", env=clean).stdout.strip() == ""
    assert _git(remote, "branch", env=clean).stdout.split() == ["seed"]

    # A pushurl that is the start of a fetch URL (here a submodule's) gets no insteadOf rule: it would block fetches.
    assert ".insteadof'" in git_push_guard(clean, repo)["GIT_CONFIG_PARAMETERS"]
    _git(repo, "config", "submodule.lib.url", f"{other}-lib", env=clean)
    assert ".insteadof'" not in git_push_guard(clean, repo)["GIT_CONFIG_PARAMETERS"]

    # It adds to what the environment already passes through git's -c channel, and works outside a repo too.
    g = git_push_guard({"GIT_CONFIG_PARAMETERS": "'core.quotepath'='false'"}, tmp_path / "not-a-repo")
    assert g["GIT_CONFIG_PARAMETERS"].startswith("'core.quotepath'='false' ")
    assert f"'url.{CODEX_NO_PUSH}.pushinsteadof'=''" in g["GIT_CONFIG_PARAMETERS"]


def test_codex_adapter_start_and_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.quotepath'='false'")
    ad = adapter_for(AgentCfg(binary="codex", model="some-codex-model", extra_args=["--skip-git-repo-check"]),
                     Permissions())
    assert isinstance(ad, CodexAdapter) and ad.network is True

    mission = tmp_path / "repo" / "kitty-specs" / "m"
    (mission / "tasks").mkdir(parents=True)
    worktree = tmp_path / "repo" / ".worktrees" / "m-lane-a"
    uploads = tmp_path / "uploads"  # read-only, with no tasks/ folder for the reviewer to write
    sb = Sandbox(read_only=[mission], scratch=tmp_path / "scratch" / "1")

    impl = ad.start("implement", "Implement WP01", worktree, None, sb)
    assert impl.argv[:5] == ["codex", "exec", "--json", "--cd", str(worktree)]
    assert impl.argv[-1] == "-" and impl.stdin == "Implement WP01"
    assert impl.argv[impl.argv.index("--model") + 1] == "some-codex-model"
    assert "--skip-git-repo-check" in impl.argv
    assert not any("dangerously" in a or "full-auto" in a for a in impl.argv)
    conf = _config(impl.argv)
    assert conf["default_permissions"] == CODEX_PROFILE
    prof = conf["permissions"][CODEX_PROFILE]
    assert prof["filesystem"] == {"/": "read", str(worktree): "write", str(sb.scratch): "write", str(mission): "read"}
    assert prof["network"]["enabled"] is True
    assert conf["approval_policy"] == "on-request" and conf["approvals_reviewer"] == "auto_review"
    note = conf["developer_instructions"]
    assert "escalated" in note and "Never push" in note and str(sb.scratch) in note
    assert "allowlist" not in note and "Write tool" not in note  # Codex has neither
    assert note in impl.display_prompt and impl.display_prompt.endswith("Implement WP01")
    # Pushes are blocked through git's own -c channel, after what the environment already had, and it is set
    # through Codex's shell policy too, so a policy that drops inherited variables can't drop it.
    guard = impl.env["GIT_CONFIG_PARAMETERS"]
    assert guard.startswith("'core.quotepath'='false' ") and CODEX_NO_PUSH in guard
    assert conf["shell_environment_policy"]["set"] == {"GIT_CONFIG_PARAMETERS": guard}

    sb_rev = Sandbox(read_only=[mission, uploads], scratch=tmp_path / "scratch" / "2")
    rev = ad.start("review", "Review WP01", worktree, None, sb_rev)
    rev_fs = _config(rev.argv)["permissions"][CODEX_PROFILE]["filesystem"]
    assert rev_fs[str(worktree)] == "write"  # the reviewer's builds and tests write there
    assert rev_fs[str(mission)] == "read"
    assert rev_fs[str(mission / "tasks")] == "write" and rev_fs[str(sb_rev.scratch)] == "write"
    assert str(uploads / "tasks") not in rev_fs
    rev_note = _config(rev.argv)["developer_instructions"]
    assert "don't edit the code under review" in rev_note and str(mission / "tasks") in rev_note
    assert "allowlist" not in rev_note and "Write tool" not in rev_note

    resumed = ad.resume("review", "Address the feedback", worktree, "thread-123", sb_rev)
    i = resumed.argv.index("resume")
    assert resumed.argv[:4] == ["codex", "exec", "--cd", str(worktree)]
    assert "-c" in resumed.argv[:i] and "--skip-git-repo-check" in resumed.argv[:i]
    assert resumed.argv[i + 1] == "--json" and resumed.argv[-2:] == ["thread-123", "-"]
    assert resumed.stdin == "Address the feedback"
    assert _config(resumed.argv)["permissions"][CODEX_PROFILE]["filesystem"] == rev_fs

    offline = adapter_for(AgentCfg(binary="codex"), Permissions(), network=False)
    off = offline.start("implement", "x", worktree, None, sb)
    assert _config(off.argv)["permissions"][CODEX_PROFILE]["network"]["enabled"] is False
    assert "--model" not in off.argv


def test_codex_phase_prompts_expand_spec_kitty_skills(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    skill = tmp_path / "repo" / ".agents" / "skills" / "spec-kitty.plan" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: spec-kitty.plan\ndescription: plan\n---\nRun the plan workflow.\n")
    claude_cmd = tmp_path / "home" / ".claude" / "commands" / "spec-kitty.plan.md"
    claude_cmd.parent.mkdir(parents=True)
    claude_cmd.write_text("Claude's plan command for $ARGUMENTS.\n")
    ad = CodexAdapter(AgentCfg(binary="codex"), Permissions())
    sb = Sandbox(read_only=[], scratch=tmp_path / "scratch")
    phase = ad.start("plan", "/spec-kitty.plan --mission m1", tmp_path / "repo", None, sb)
    assert phase.stdin.startswith("Run the plan workflow.") and "--mission m1" in phase.stdin
    assert "name: spec-kitty.plan" not in phase.stdin and "Claude's" not in phase.stdin
    # Other agents don't get Codex's skills.
    claude_cmd.unlink()
    from conductor.frameworks.spec_kitty import SpecKittyFramework
    assert SpecKittyFramework().expand_slash_command("/spec-kitty.plan x", tmp_path / "repo") == "/spec-kitty.plan x"
    # A role that isn't a phase gets its prompt as is.
    assert ad.start("implement", "/spec-kitty.plan x", tmp_path / "repo", None, sb).stdin == "/spec-kitty.plan x"


def test_codex_review_with_openspec_writes_worktree_and_feedback(tmp_path):
    ad = CodexAdapter(AgentCfg(binary="codex"), Permissions(), framework=OpenSpecFramework())
    feedback = tmp_path / "feedback"
    sb = Sandbox(read_only=[tmp_path / "openspec" / "changes" / "c"], scratch=tmp_path / "s", writable=[feedback])
    fs = _config(ad.start("review", "Review", tmp_path / "wt", None, sb).argv)["permissions"][CODEX_PROFILE]["filesystem"]
    assert fs == {"/": "read", str(tmp_path / "wt"): "write", str(tmp_path / "s"): "write", str(feedback): "write",
                  str(tmp_path / "openspec" / "changes" / "c"): "read"}


def test_codex_log_parsing_and_stream_renderer():
    log = FIXTURES / "run.jsonl"
    lines = log.read_text().splitlines()
    assert parse_session_id(log) == "01a275eb-72cd-70c1-af1f-fa45e7b2c22b"
    res = parse_result(log)
    assert res["session_id"] == "01a275eb-72cd-70c1-af1f-fa45e7b2c22b"
    # The "Model metadata ... not found" item is a warning, not a failure.
    assert res["is_error"] is False and "api_error" not in res
    assert res["summary"] == "WP01 implemented and moved to for_review."
    assert res["cost_usd"] is None and res["tokens"]["output_tokens"] == 15

    renderer = StreamRenderer()
    out = [item for line in lines for item in renderer.feed(line)]
    kinds = [x["kind"] for x in out]
    assert kinds[0] == "system" and kinds[-1] == "final" and "text" in kinds
    shells = [x for x in out if "shell:" in x.get("text", "")]
    assert len(shells) == 3  # one per finished command, none for item.started
    texts = "\n".join(x.get("text", "") for x in out)
    assert "Read-only file system" in texts and "declined" in texts and "COMMITTED" in texts
    assert "edit:" in texts and "/w/src/app.py" in texts
    assert "WP01 implemented" in texts and "out 15" in out[-1]["text"]
    assert render_event(lines[0])["kind"] == "system"


def test_codex_usage_limit_cuts_the_run(tmp_path):
    log = FIXTURES / "usage_limit.jsonl"
    res = parse_result(log)
    assert res["is_error"] is True and res["api_error"] == USAGE_LIMIT
    assert "usage limit" in res["summary"]

    u = usage.from_log(log)
    assert u is not None and u.status == "rejected" and u.limited
    expected = time.mktime(time.strptime("2026-12-15 02:00", "%Y-%m-%d %H:%M"))
    assert u.resets_at == expected
    assert usage.parse_codex_retry_at("try again at Mar 3rd, 2027 11:30 PM.") == time.mktime(
        time.strptime("2027-03-03 23:30", "%Y-%m-%d %H:%M"))
    assert usage.parse_codex_retry_at("no date here") is None
    # A reset later the same day is named by its time alone.
    one_pm = time.mktime(time.strptime("2026-12-14 13:00", "%Y-%m-%d %H:%M"))
    # Read against when the log was written, not when it is read (after a restart, say).
    same_day = tmp_path / "same_day.jsonl"
    same_day.write_text(json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit. "
                                    "Try again at 6:30 PM."}}) + "\n")
    os.utime(same_day, (one_pm, one_pm))
    assert usage.from_log(same_day).resets_at == one_pm + 5.5 * 3600
    assert usage.parse_codex_retry_at("or try again at 6:30 PM.", now=one_pm) == one_pm + 5.5 * 3600
    assert usage.parse_codex_retry_at("or try again at 9:15 AM.", now=one_pm) == one_pm + 20.25 * 3600

    # A later turn that completed means the limit is over: the log reads as allowed, newer than the rejection.
    later = tmp_path / "later.jsonl"
    later.write_text(log.read_text() + json.dumps({"type": "turn.started"}) + "\n"
                     + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1}}) + "\n")
    ok = usage.from_log(later)
    assert ok is not None and ok.status == "allowed" and not ok.limited
    assert parse_result(later)["is_error"] is False

    # A turn that failed for another reason isn't a quota cut, even after a retried quota error in the turn;
    # the run's result and the usage reading agree.
    other = tmp_path / "other.jsonl"
    other.write_text("".join(json.dumps(e) + "\n" for e in [
        {"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"},
        {"type": "error", "message": "429 Too Many Requests"},
        {"type": "turn.failed", "error": {"message": "context window exceeded"}}]))
    assert usage.from_log(other) is None
    res_other = parse_result(other)
    assert res_other["is_error"] is True and "api_error" not in res_other


def test_codex_transient_and_other_errors(tmp_path):
    def result(*events):
        p = tmp_path / "r.jsonl"
        p.write_text("".join(json.dumps(e) + "\n" for e in events))
        return parse_result(p)

    start = [{"type": "thread.started", "thread_id": "t1"}, {"type": "turn.started"}]
    ok = result(*start, {"type": "error", "message": "Reconnecting... 2/5"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
                {"type": "turn.completed", "usage": {}})
    assert ok["is_error"] is False and ok["summary"] == "done"

    bad = result(*start, {"type": "turn.failed", "error": {"message": "stream disconnected before completion"}})
    assert bad["is_error"] is True and "api_error" not in bad and "stream disconnected" in bad["summary"]

    # Killed mid-turn: no end event, so the run's outcome is unknown (the runner decides from the exit code).
    cut = result(*start, {"type": "item.completed", "item": {"type": "agent_message", "text": "half"}})
    assert "is_error" not in cut and cut["session_id"] == "t1"


def test_codex_rate_limits_from_the_app_server():
    res = {
        "rateLimits": {"primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": 4102444800}},
        "rateLimitsByLimitId": {"codex": {
            "limitId": "codex",
            "primary": {"usedPercent": 42, "windowDurationMins": 300, "resetsAt": 4102444800},
            "secondary": {"usedPercent": 85, "windowDurationMins": 10080, "resetsAt": 4103000000},
            "rateLimitReachedType": None,
        }},
    }
    u = usage.parse_codex_rate_limits(res, now=1000.0)
    assert u is not None and not u.limited and u.source == "codex usage"
    assert [(w.name, w.pct, w.status) for w in u.windows] == [
        ("five_hour", 42, "allowed"), ("seven_day", 85, "allowed_warning")]

    res["rateLimitsByLimitId"]["codex"]["primary"]["usedPercent"] = 100
    lim = usage.parse_codex_rate_limits(res, now=1000.0)
    assert lim.limited and lim.resets_at == 4102444800

    reached = {"rateLimits": {"primary": {"usedPercent": 97, "windowDurationMins": 300, "resetsAt": 4102444800},
                              "rateLimitReachedType": "rate_limit_reached"}}
    r = usage.parse_codex_rate_limits(reached, now=1000.0)
    assert r.limited and r.resets_at == 4102444800
    # Reached at 99.6% (shown rounded): the fullest window blocks, not the one that resets last.
    reached["rateLimits"]["secondary"] = {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 4103000000}
    r2 = usage.parse_codex_rate_limits(reached, now=1000.0)
    assert r2.limited and r2.resets_at == 4102444800
    assert usage.parse_codex_rate_limits({}) is None
    assert usage.parse_codex_rate_limits({"rateLimitsByLimitId": [], "rateLimits": None}) is None


FAKE_APP_SERVER = """\
import json, sys
mode = {mode!r}
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    m = msg["method"]
    if m == "initialize":
        out = {{"result": {{"userAgent": "fake"}}}}
    elif m == "account/read":
        acct = {{"chatgpt": {{"type": "chatgpt", "email": "a@b.c", "planType": "plus"}},
                 "nowindows": {{"type": "chatgpt", "email": "a@b.c", "planType": "enterprise"}},
                 "apikey": {{"type": "apiKey"}}, "none": None}}[mode]
        out = {{"result": {{"account": acct, "requiresOpenaiAuth": True}}}}
    elif m == "account/rateLimits/read" and mode == "chatgpt":
        out = {{"result": {{"rateLimits": {{"primary": {{"usedPercent": 25, "windowDurationMins": 300,
                                                         "resetsAt": 4102444800}}}}}}}}
    elif m == "account/rateLimits/read" and mode == "nowindows":
        out = {{"result": {{"rateLimits": {{"primary": None, "secondary": None}}}}}}
    else:
        out = {{"error": {{"code": -32600, "message": "codex account authentication required to read rate limits"}}}}
    print(json.dumps({{"id": msg["id"], **out}}), flush=True)
"""


def _fake_codex(tmp_path: Path, mode: str) -> Path:
    d = tmp_path / mode
    d.mkdir()
    script = d / "app_server.py"
    script.write_text(FAKE_APP_SERVER.format(mode=mode))
    fake = d / "codex"
    fake.write_text(f'#!/bin/sh\n[ "$1" = app-server ] || exit 2\nexec "{sys.executable}" "{script}"\n')
    fake.chmod(0o755)
    return fake


def test_poll_codex_through_the_app_server(tmp_path):
    u = usage.poll(str(_fake_codex(tmp_path, "chatgpt")), tmp_path, timeout=20, kind="codex")
    assert u.error is None and u.source == "codex usage"
    assert [(w.name, w.pct) for w in u.windows] == [("five_hour", 25)]

    api = usage.poll_codex(str(_fake_codex(tmp_path, "apikey")), tmp_path, timeout=20)
    assert api.source == "codex api key" and api.error is None and not api.windows

    plan = usage.poll_codex(str(_fake_codex(tmp_path, "nowindows")), tmp_path, timeout=20)
    assert plan.source == "codex plan" and plan.error is None and plan.source in usage.NO_WINDOW_SOURCES

    none = usage.poll_codex(str(_fake_codex(tmp_path, "none")), tmp_path, timeout=20)
    assert none.error and "not signed in" in none.error

    missing = usage.poll_codex(str(tmp_path / "no-such-codex"), tmp_path, timeout=5)
    assert missing.error and "usage check failed" in missing.error


def test_runner_captures_codex_thread_and_summary(tmp_path):
    st = State(tmp_path / "db.sqlite")
    rn = Runner(st, tmp_path / "data")
    fake = tmp_path / "codex"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "assert sys.argv[1:3] == ['exec', '--json'] and sys.argv[-1] == '-'\n"
        "prompt = sys.stdin.read()\n"
        "assert prompt == 'Review WP01'\n"
        "for ev in [{'type':'thread.started','thread_id':'thread-42'}, {'type':'turn.started'},\n"
        "           {'type':'item.completed','item':{'id':'i0','type':'agent_message','text':'LGTM'}},\n"
        "           {'type':'turn.completed','usage':{'input_tokens':5,'output_tokens':1}}]:\n"
        "    print(json.dumps(ev), flush=True)\n"
    )
    fake.chmod(0o755)

    def run(launch):
        rid = st.add_run(project="p", mission="m", wp="WP01", role="review", agent="codex")
        rn.start(rid, launch)
        for _ in range(100):
            if rn.reap(60):
                break
            time.sleep(0.05)
        return st.run(rid)

    ad = CodexAdapter(AgentCfg(binary=str(fake)), Permissions())
    r = run(ad.start("review", "Review WP01", tmp_path, None))
    assert r.status == "succeeded" and r.session_id == "thread-42" and r.summary == "LGTM"

    # A run that only ran commands still delivered something.
    tools_only = tmp_path / "codex-tools"
    tools_only.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "sys.stdin.read()\n"
        "for ev in [{'type':'thread.started','thread_id':'t2'}, {'type':'turn.started'},\n"
        "           {'type':'item.completed','item':{'id':'i0','type':'command_execution','command':'ls',\n"
        "            'aggregated_output':'','exit_code':0,'status':'completed'}},\n"
        "           {'type':'turn.completed','usage':{}}]:\n"
        "    print(json.dumps(ev), flush=True)\n"
    )
    tools_only.chmod(0o755)
    r2 = run(CodexAdapter(AgentCfg(binary=str(tools_only)), Permissions()).start("review", "x", tmp_path, None))
    assert r2.status == "succeeded" and r2.error is None


def test_scheduler_passes_network_policy_to_codex(tmp_path, monkeypatch):
    from conductor import health as health_mod
    monkeypatch.setattr(health_mod, "check", lambda a: Health(True, "ready"))
    monkeypatch.setattr(usage, "poll", lambda binary, cwd, timeout=60, kind="claude", model=None: usage.Usage(
        [usage.Window("five_hour", 0.4, 4102444800, "allowed")], "allowed", None, time.time(), source="codex usage")
        if kind == "codex" else usage.Usage(at=time.time(), source="usage command"))
    (tmp_path / ".kittify").mkdir()
    cfg_path = tmp_path / "conductor.yaml"
    cfg_path.write_text(
        f"projects:\n  - path: {tmp_path}\n"
        "agents:\n"
        "  claude:\n    binary: claude\n    fallback: codex\n"
        "  codex:\n    binary: codex\n"
        "routing:\n  implement: codex\n  review: claude\n"
        "policy:\n  network_mode: disabled\n"
        f"data_dir: {tmp_path / 'data'}\n"
    )
    app = create_app(cfg_path)
    with TestClient(app) as client:
        sched = app.state.sched
        ad = sched.adapter("codex", tmp_path)
        assert isinstance(ad, CodexAdapter) and ad.network is False
        sched.usage["codex"] = usage.Usage([usage.Window("five_hour", 0.4, 4102444800, "allowed")], "allowed",
                                           None, time.time(), source="codex usage")
        sched.health["codex"] = Health(True, "ready")
        hp = client.get("/p/health")
        assert "codex" in hp.text and "5h 40%" in hp.text


def test_api_key_agent_is_held_after_a_quota_error(tmp_path, monkeypatch):
    import asyncio
    from conductor import health as health_mod
    from conductor import scheduler as sched_mod
    from conductor.kitty import Kitty
    monkeypatch.setattr(health_mod, "check", lambda a: Health(True, "ready"))
    (tmp_path / ".kittify").mkdir()
    cfg = Config(projects=[ProjectCfg(path=tmp_path)],
                 agents={"claude": AgentCfg(binary="claude"), "codex": AgentCfg(binary="codex", fallback="claude")},
                 routing=Routing(implement="codex", review="claude"), data_dir=tmp_path / "data")
    st = State(tmp_path / "db.sqlite")
    sch = sched_mod.Scheduler(cfg, tmp_path / "c.yaml", st, Kitty(), Runner(st, cfg.data_dir))
    now = time.time()
    sch._polled[("codex", "codex", "")] = usage.Usage(at=now, source="codex api key")
    sch._polled[("claude", "claude", "")] = usage.Usage([usage.Window("five_hour", 0.1, now + 3600, "allowed")],
                                                        "allowed", None, now, source="usage command")
    rid = st.add_run(project="p", mission="m", wp="WP01", role="implement", agent="codex")
    log = tmp_path / "quota.jsonl"
    log.write_text(json.dumps({"type": "turn.failed",
                               "error": {"message": "Quota exceeded. Check your plan and billing details."}}) + "\n")
    st.update_run(rid, log_path=str(log))

    asyncio.run(sch.refresh_health())
    assert "codex" in sch.limited and not sch.health["codex"].ok
    assert sch.usage["codex"].resets_at == pytest.approx(log.stat().st_mtime + sched_mod.API_KEY_QUOTA_BACKOFF, abs=5)

    # A later run that finished clears it at once.
    rid2 = st.add_run(project="p", mission="m", wp="WP01", role="implement", agent="codex")
    ok_log = tmp_path / "ok.jsonl"
    ok_log.write_text(json.dumps({"type": "turn.completed", "usage": {}}) + "\n")
    os.utime(ok_log, (log.stat().st_mtime + 10, log.stat().st_mtime + 10))
    st.update_run(rid2, log_path=str(ok_log))
    asyncio.run(sch.refresh_health())
    assert "codex" not in sch.limited and sch.health["codex"].ok

    # Without one, it is ready again once the wait is over (a held run resumes; another quota error waits again).
    st.update_run(rid2, log_path=None)
    asyncio.run(sch.refresh_health())
    assert "codex" in sch.limited
    monkeypatch.setattr(time, "time", lambda: now + sched_mod.API_KEY_QUOTA_BACKOFF + 60)
    asyncio.run(sch.refresh_health())
    assert "codex" not in sch.limited and sch.health["codex"].ok
