"""The test gate before review: a project's `check_command` runs in the WP's worktree after the implementer
hands the WP on and before any reviewer starts. No agent CLI is needed: the check is a plain shell command."""
import asyncio
import json
import time
from pathlib import Path

import pytest

from conductor.agents import Launch
from conductor.config import AgentCfg, Config, Limits, ProjectCfg, Routing
from conductor.health import Health
from conductor.kitty import Kitty
from conductor.runner import Runner
from conductor.scheduler import Scheduler, Snapshot, WPInfo, check_failures, check_fix_prompt, decide
from conductor.state import CHECK, Run, State


@pytest.fixture
def cfg(tmp_path):
    (tmp_path / ".kittify").mkdir()
    return Config(
        projects=[ProjectCfg(path=tmp_path, check_command="npm run check")],
        agents={"strata": AgentCfg(binary="claude-strata"), "claude": AgentCfg(binary="claude", max_parallel=2)},
        routing=Routing(implement="strata", review="claude"),
        limits=Limits(max_review_cycles=3, max_nudges=1),
    )


def run(id=1, role="implement", status="succeeded", kind="primary", agent="strata", error=None, summary=None,
        exit_code=0):
    return Run(id=id, project="p", mission="m", wp="WP01", role=role, kind=kind, parent_id=None, agent=agent,
               status=status, pid=1, session_id=None if role == CHECK else "s", workspace="/w", prompt_file=None,
               log_path=None, cmd=None, exit_code=exit_code, cost_usd=None, summary=summary, error=error,
               outcome=None, meta=json.dumps({"command": "npm run check"}) if role == CHECK else None,
               started_at=time.time(), ended_at=None)


def check(id=2, status="succeeded", error=None, exit_code=0):
    return run(id=id, role=CHECK, kind=CHECK, status=status, agent="kitty-conductor", error=error,
               exit_code=exit_code)


CAP = {"strata": 1, "claude": 2}
OK = {"strata": True, "claude": True}
REVIEW = [WPInfo("WP01", "for_review", [], lane_id="lane-a")]


def gate(latest, fails=None, limit=3, wps=REVIEW, limited=(), implementers=None, busy=(), cfg=None):
    acts = decide(Snapshot("p", "m", list(wps), {}, 0.0), latest, {}, {}, cfg, CAP, OK, set(busy),
                  limited=set(limited), implementers={"WP01": "strata"} if implementers is None else implementers,
                  check_limit=limit, check_failures=fails or {})
    return [(a.kind, a.wp, a.agent, a.run_id) for a in acts]


# ---- decide() --------------------------------------------------------------------------------------------
def test_without_a_check_command_review_starts_right_away(cfg):
    assert gate({"WP01": run()}, limit=None, cfg=cfg) == [("review", "WP01", "claude", None)]


def test_hand_off_runs_the_check_before_any_review(cfg):
    assert gate({"WP01": run()}, cfg=cfg) == [("check", "WP01", None, None)]
    # moved to for_review by a human (no run yet): checked too
    assert gate({}, cfg=cfg) == [("check", "WP01", None, None)]
    # a check lost to a conductor restart is run again
    assert gate({"WP01": check(status="lost")}, cfg=cfg) == [("check", "WP01", None, None)]


def test_the_check_holds_its_worktree(cfg):
    # WP02 shares the lane worktree: it must not start while WP01's check runs there
    wps = [*REVIEW, WPInfo("WP02", "planned", [], lane_id="lane-a", ready=True)]
    assert gate({"WP01": run()}, wps=wps, cfg=cfg) == [("check", "WP01", None, None)]


def test_a_passed_check_starts_the_review_by_someone_else(cfg):
    assert gate({"WP01": check()}, cfg=cfg) == [("review", "WP01", "claude", None)]


def test_a_failed_check_goes_back_to_the_implementer_not_a_reviewer(cfg):
    failed = check(status="failed", error="exit 1", exit_code=1)
    assert gate({"WP01": failed}, fails={"WP01": 1}, cfg=cfg) == [("check_fix", "WP01", "strata", 2)]
    assert gate({"WP01": failed}, fails={"WP01": 2}, cfg=cfg) == [("check_fix", "WP01", "strata", 2)]
    # the implementer is out of quota: the fix waits for it (no reviewer is started meanwhile)
    assert gate({"WP01": failed}, fails={"WP01": 1}, limited={"strata"}, cfg=cfg) == [("hold", "WP01", "strata", None)]


def test_too_many_failed_checks_block_the_wp(cfg):
    failed = check(status="failed", error="exit 1", exit_code=1)
    assert gate({"WP01": failed}, fails={"WP01": 3}, cfg=cfg) == [("block", "WP01", None, None)]
    assert gate({"WP01": failed}, fails={"WP01": 1}, limit=1, cfg=cfg) == [("block", "WP01", None, None)]


def test_failed_check_without_an_implementer_or_stopped_by_you_is_flagged(cfg):
    failed = check(status="failed", error="exit 1", exit_code=1)
    assert gate({"WP01": failed}, fails={"WP01": 1}, implementers={}, cfg=cfg) == [("flag", "WP01", None, None)]
    assert gate({"WP01": check(status="killed", error="stopped from dashboard")}, cfg=cfg) == \
        [("flag", "WP01", None, None)]


def test_the_fix_run_is_checked_again(cfg):
    assert gate({"WP01": run(id=3, kind="check_fix")}, fails={"WP01": 1}, cfg=cfg) == [("check", "WP01", None, None)]
    # a fix session you stopped is flagged, not re-checked and resumed behind your back
    assert gate({"WP01": run(id=3, kind="check_fix", status="killed")}, fails={"WP01": 1}, cfg=cfg) == \
        [("flag", "WP01", None, None)]
    # a fix the usage limit cut off waits for quota instead of spending a failed check
    cut = run(id=3, kind="check_fix", status="failed", error="usage_limit_reached")
    assert gate({"WP01": cut}, fails={"WP01": 1}, limited={"strata"}, cfg=cfg) == [("hold", "WP01", "strata", None)]


def test_check_failures_count_the_current_series_only():
    fix = lambda i: run(id=i, kind="check_fix")  # noqa: E731
    failed = lambda i: check(id=i, status="failed")  # noqa: E731
    # newest first: failed, fix, failed, fix, failed → 3 in a row
    assert check_failures([failed(5), fix(4), failed(3), fix(2), failed(1)]) == 3
    # a rework (after an Unblock), a review or a reply to your message starts a new series
    assert check_failures([failed(5), run(id=4, kind="rework"), failed(3), failed(2)]) == 1
    assert check_failures([failed(5), fix(4), check(id=3), failed(2)]) == 1  # a pass ends it
    assert check_failures([check(id=3, status="killed"), failed(2)]) == 1    # a stop counts neither way
    assert check_failures([run(id=1)]) == 0


def test_fix_prompt_names_the_command_the_output_and_the_lane():
    c = check(status="failed", error="exit 2", exit_code=2)
    c.summary = "FAIL src/mul.test.ts > mul > multiplies"
    p = check_fix_prompt("WP03", "npm run check", c)
    assert "`npm run check`" in p and "exit 2" in p and "FAIL src/mul.test.ts" in p
    assert "WP03 stays for_review" in p and "don't move it" in p


def test_check_settings_and_their_defaults(tmp_path):
    (tmp_path / ".kittify").mkdir()
    p = ProjectCfg(path=tmp_path)
    assert p.check_command is None and p.check_timeout_min == 20 and p.max_check_failures == 3
    assert ProjectCfg(path=tmp_path, check_command="   ").check_command is None
    with pytest.raises(ValueError):
        ProjectCfg(path=tmp_path, check_command="make check", max_check_failures=0)


# ---- the runner: a check is a plain command ---------------------------------------------------------------
def start_check(st, rn, tmp_path, script, timeout_min=20):
    rid = st.add_run(project="p", mission="m", wp="WP01", role=CHECK, kind=CHECK, agent="kitty-conductor",
                     workspace=str(tmp_path), meta={"command": script, "timeout_min": timeout_min})
    rn.start(rid, Launch(argv=["/bin/sh", "-c", script], stdin="", cwd=tmp_path, display_prompt=f"$ {script}",
                         merge_stderr=True))
    return rid


def reap_until_done(rn, rid, timeout_min=60, wait=15.0):
    end = time.time() + wait
    while time.time() < end:
        if rid in rn.reap(timeout_min):
            return
        time.sleep(0.05)
    raise AssertionError(f"run {rid} did not end")


def test_check_outcome_is_the_exit_code_and_its_output_is_kept(tmp_path):
    st = State(tmp_path / "db")
    rn = Runner(st, tmp_path / "data")
    bad = start_check(st, rn, tmp_path, "echo compiling; echo 'error TS2345' >&2; exit 3")
    good = start_check(st, rn, tmp_path, "echo all good")
    reap_until_done(rn, bad)
    reap_until_done(rn, good)
    r = st.run(bad)
    assert r.status == "failed" and r.exit_code == 3 and r.error == "exit 3"
    assert "compiling" in r.summary and "error TS2345" in r.summary  # stderr is in the log too
    assert "error TS2345" in rn.log_path(bad).read_text()  # what the live transcript shows
    g = st.run(good)
    assert g.status == "succeeded" and g.error is None and g.summary == "all good"  # no output is not "empty"


def test_a_check_over_its_own_timeout_fails(tmp_path):
    st = State(tmp_path / "db")
    rn = Runner(st, tmp_path / "data")
    rid = start_check(st, rn, tmp_path, "echo started; sleep 30", timeout_min=1)
    st.update_run(rid, started_at=time.time() - 61)  # past its 1 minute, well under the agents' 60
    reap_until_done(rn, rid, timeout_min=60)
    r = st.run(rid)
    assert r.status == "failed" and r.error == "timed out after 1 min"


def test_check_left_by_an_earlier_conductor_is_lost_not_failed(tmp_path):
    st = State(tmp_path / "db")
    rn = Runner(st, tmp_path / "data")
    rid = st.add_run(project="p", mission="m", wp="WP01", role=CHECK, kind=CHECK, agent="kitty-conductor",
                     meta={"command": "true", "timeout_min": 20})
    st.update_run(rid, pid=2 ** 22 + 12345)  # not running, and not ours to wait() on
    assert rn.reap(60) == [rid]
    assert st.run(rid).status == "lost"


def test_output_tail_starts_at_a_line(tmp_path):
    st = State(tmp_path / "db")
    rn = Runner(st, tmp_path / "data")
    rn.log_path(7).write_text("".join(f"line {i}\n" for i in range(2000)))
    tail = rn.output_tail(7, limit=100)
    assert tail.startswith("…line ") and tail.endswith("line 1999") and len(tail) <= 101


# ---- the scheduler on a spec-kitty project ----------------------------------------------------------------
def test_spec_kitty_wp_is_checked_sent_back_rechecked_then_reviewed(tmp_path, cfg):
    project = tmp_path.name
    wt = tmp_path / "worktree"
    wt.mkdir()
    cfg.data_dir = tmp_path / "data"
    cfg.projects[0].check_command = "test -f fixed.txt || { echo 'mul() returns a + b'; exit 1; }"
    st = State(tmp_path / "db")
    rn = Runner(st, cfg.data_dir)
    sch = Scheduler(cfg, tmp_path / "c.yaml", st, Kitty(), rn)
    sch.health = {"strata": Health(True, "ok"), "claude": Health(True, "ok")}
    impl = st.add_run(project=project, mission="m", wp="WP01", role="implement", agent="strata",
                      session_id="sess-1", workspace=str(wt))
    st.update_run(impl, status="succeeded")

    async def fake_snapshot(p, m):
        return Snapshot(p, m, [WPInfo("WP01", "for_review", [])], {}, 0.0)
    sch.snapshot = fake_snapshot
    sch.project_path = lambda p: tmp_path
    asked = []
    sch.kitty.resolve_workspace = lambda *a: asked.append(a[2]) or {"workspace_path": str(wt)}
    history, agents, reviews = [], [], []
    sch.kitty.add_history = lambda *a: history.append(a[4])
    real_launch = sch._launch

    def launch(run_id, ln):  # checks run for real; agent sessions are only recorded
        if ln.merge_stderr:
            return real_launch(run_id, ln)
        agents.append(ln)
        return True
    sch._launch = launch

    async def fake_review(p, m, wp, agent):
        reviews.append((wp, agent))
    sch.review = fake_review

    def step():
        asyncio.run(sch.build_step(project, "m"))

    def finish(rid):
        reap_until_done(rn, rid)
        asyncio.run(sch._log_ended(st.run(rid)))

    step()  # the implementer handed WP01 on: the check runs in its worktree, no review yet
    first = st.latest_run(project, "m", "WP01")
    assert first.is_check and first.workspace == str(wt) and asked == ["WP01"] and reviews == []
    finish(first.id)
    assert st.run(first.id).status == "failed" and "mul() returns a + b" in st.run(first.id).summary

    step()  # the failure goes back to the implementer's own session, with the output
    fix = st.latest_run(project, "m", "WP01")
    assert fix.kind == "check_fix" and fix.role == "implement" and fix.parent_id == impl and reviews == []
    argv, prompt = agents[0].argv, agents[0].stdin
    assert argv[argv.index("--resume") + 1] == "sess-1"
    assert "mul() returns a + b" in prompt and "WP01 stays for_review" in prompt
    assert any("check failed" in h for h in history)

    (wt / "fixed.txt").write_text("ok")  # the implementer fixed it
    st.update_run(fix.id, status="succeeded", ended_at=time.time())
    step()  # checked again
    second = st.latest_run(project, "m", "WP01")
    assert second.is_check and second.id != first.id
    finish(second.id)
    assert st.run(second.id).status == "succeeded"
    step()  # passed: now the reviewer starts
    assert reviews == [("WP01", "claude")]
    assert any("passed" in h for h in history)


def test_without_a_check_command_nothing_changes(tmp_path, cfg):
    cfg.projects[0].check_command = None
    cfg.data_dir = tmp_path / "data"
    st = State(tmp_path / "db")
    sch = Scheduler(cfg, tmp_path / "c.yaml", st, Kitty(), Runner(st, cfg.data_dir))
    sch.health = {"strata": Health(True, "ok"), "claude": Health(True, "ok")}
    impl = st.add_run(project=tmp_path.name, mission="m", wp="WP01", role="implement", agent="strata",
                      session_id="s", workspace=str(tmp_path))
    st.update_run(impl, status="succeeded")

    async def fake_snapshot(p, m):
        return Snapshot(p, m, [WPInfo("WP01", "for_review", [])], {}, 0.0)
    sch.snapshot = fake_snapshot
    reviews = []

    async def fake_review(p, m, wp, agent):
        reviews.append((wp, agent))
    sch.review = fake_review
    asyncio.run(sch.build_step(tmp_path.name, "m"))
    assert reviews == [("WP01", "claude")]
    assert not any(r.is_check for r in st.runs())


def test_check_output_that_parses_as_json_stays_plain_text():
    from conductor.agents import StreamRenderer, render_event
    assert render_event("42") == {"kind": "raw", "text": "42"}
    assert StreamRenderer().feed("true") == [{"kind": "raw", "text": "true"}]
    assert StreamRenderer().feed('"ok"') == [{"kind": "raw", "text": '"ok"'}]


def test_a_message_goes_to_the_agent_not_the_check_run(tmp_path, cfg):
    cfg.data_dir = tmp_path / "data"
    st = State(tmp_path / "db")
    sch = Scheduler(cfg, tmp_path / "c.yaml", st, Kitty(), Runner(st, cfg.data_dir))
    sch.health = {"strata": Health(True, "ok"), "claude": Health(True, "ok")}
    impl = st.add_run(project="p", mission="m", wp="WP01", role="implement", agent="strata",
                      session_id="sess-1", workspace=str(tmp_path))
    st.update_run(impl, status="succeeded")
    chk = st.add_run(project="p", mission="m", wp="WP01", role=CHECK, kind=CHECK, agent="kitty-conductor",
                     workspace=str(tmp_path), meta={"command": "false"})
    st.update_run(chk, status="failed", error="exit 1")

    async def fake_snapshot(p, m):
        return Snapshot(p, m, [WPInfo("WP01", "for_review", [])], {}, 0.0)
    sch.snapshot = fake_snapshot
    sch.project_path = lambda p: tmp_path
    launched = []
    sch._launch = lambda run_id, ln: launched.append(ln) or True
    sch.kitty.add_history = lambda *a: None
    st.add_message("p", "m", "WP01", "why does the check fail?")
    asyncio.run(sch.deliver_messages())
    chat = st.latest_run("p", "m", "WP01")
    assert chat.kind == "chat" and chat.parent_id == impl and chat.session_id == "sess-1"
    assert st.messages(wp="WP01")[0]["status"] == "sent"
