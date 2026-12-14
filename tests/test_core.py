import json
import time
from pathlib import Path

import pytest

from conductor.agents import ClaudeAdapter
from conductor.config import AgentCfg, Config, Limits, Permissions, ProjectCfg, Routing
from conductor.kitty import Kitty, KittyError, parse_action_output, parse_envelope
from conductor.scheduler import Snapshot, WPInfo, decide, run_outcome
from conductor.state import Run, State


@pytest.fixture
def cfg(tmp_path):
    (tmp_path / ".kittify").mkdir()
    return Config(
        projects=[ProjectCfg(path=tmp_path)],
        agents={"strata": AgentCfg(binary="claude-strata"), "claude": AgentCfg(binary="claude", max_parallel=2)},
        routing=Routing(implement="strata", review="claude"),
        limits=Limits(max_review_cycles=3, max_nudges=1),
    )


def run(id=1, role="implement", status="succeeded", kind="primary", agent="strata", outcome=None, wp="WP01",
        summary=None, error=None):
    return Run(id=id, project="p", mission="m", wp=wp, role=role, kind=kind, parent_id=None, agent=agent,
               status=status, pid=1, session_id="s", workspace="/w", prompt_file=None, log_path=None, cmd=None,
               exit_code=0, cost_usd=None, summary=summary, error=error,
               outcome=json.dumps(outcome) if outcome else None, meta=None, started_at=time.time(), ended_at=None)


def snap(*wps):
    return Snapshot("p", "m", list(wps), {}, 0.0)


CAP = {"strata": 1, "claude": 2}
OK = {"strata": True, "claude": True}


def d(cfg, s, latest=None, nudges=None, flags=None, cap=CAP, healthy=OK, busy=(), limited=()):
    return [(a.kind, a.wp, a.agent) for a in
            decide(s, latest or {}, nudges or {}, flags or {}, cfg, cap, healthy, set(busy), limited=set(limited))]


def test_ready_planned_goes_to_implementer(cfg):
    assert d(cfg, snap(WPInfo("WP01", "planned", [], ready=True))) == [("implement", "WP01", "strata")]


def test_not_ready_waits(cfg):
    assert d(cfg, snap(WPInfo("WP02", "planned", ["WP01"], ready=False), WPInfo("WP01", "in_progress", []))) == []


def test_for_review_goes_to_reviewer(cfg):
    s = snap(WPInfo("WP01", "for_review", []))
    assert d(cfg, s, {"WP01": run(outcome={"status": "done"})}) == [("review", "WP01", "claude")]


def test_reviewer_at_its_limit_held_or_self_review_exception(cfg):
    # The reviewer (claude) is out of quota; the only fallback would be strata, which implemented
    # WP01. A held WP is never a silent skip, and with a fallback configured the quota exception
    # lets the implementer review its own WP instead of stalling the build.
    from conductor.config import Config as C
    cfg_fallback = C(projects=cfg.projects,
                     agents={"strata": AgentCfg(binary="claude-strata"),
                             "claude": AgentCfg(binary="claude", max_parallel=2, fallback="strata")},
                     routing=cfg.routing, limits=cfg.limits)
    s = snap(WPInfo("WP01", "for_review", []))
    impl = run(outcome={"status": "done"})  # implement by strata
    # no fallback configured: claude is the only reviewer, it is limited → held with an explanation
    assert d(cfg, s, {"WP01": impl}, limited={"claude"}) == [("hold", "WP01", "claude")]
    # quota exception: strata is claude's fallback → it reviews its own WP now
    assert d(cfg_fallback, s, {"WP01": impl}, limited={"claude"}) == [("review", "WP01", "strata")]
    # the exception only covers the implementer fallback: an unrelated healthy agent is not dragged in
    assert d(cfg, s, {"WP01": impl}, limited={"claude"}) == [("hold", "WP01", "claude")]
    # reviewer not limited: the implementer never reviews, no exception needed
    assert d(cfg_fallback, s, {"WP01": impl}) == [("review", "WP01", "claude")]


def test_cut_off_review_hands_off_to_implementer_when_it_is_the_only_fallback(cfg):
    # A review run the limit cut off, in_review: the only available fallback is the implementer,
    # so the implementer finishes its own review rather than the mission waiting for quota.
    from conductor.config import Config as C
    cfg_fallback = C(projects=cfg.projects,
                     agents={"strata": AgentCfg(binary="claude-strata"),
                             "claude": AgentCfg(binary="claude", max_parallel=2, fallback="strata")},
                     routing=cfg.routing, limits=cfg.limits)
    s = snap(WPInfo("WP01", "in_review", []))
    cut = run(id=9, role="review", agent="claude", status="failed", error="usage_limit_reached")
    # no fallback configured → held
    assert [(a.kind, a.agent) for a in decide(
        s, {"WP01": cut}, {}, {}, cfg, CAP, OK, set(), limited={"claude"},
        implementers={"WP01": "strata"})] == [("hold", "claude")]
    # strata is claude's only fallback → it takes over its own review
    assert [(a.kind, a.wp, a.agent) for a in decide(
        s, {"WP01": cut}, {}, {}, cfg_fallback, CAP, OK, set(), limited={"claude"},
        implementers={"WP01": "strata"})] == [("handoff", "WP01", "strata")]


def test_run_ended_without_hand_off_nudges_then_conductor_submits(cfg):
    s = snap(WPInfo("WP01", "in_progress", []))
    assert d(cfg, s, {"WP01": run()}) == [("nudge", "WP01", "strata")]
    assert d(cfg, s, {"WP01": run(kind="nudge")}, nudges={"WP01": 1}) == [("submit", "WP01", "strata")]


def test_agent_blocked_wp_is_flagged(cfg):
    s = snap(WPInfo("WP01", "blocked", []))
    assert d(cfg, s, {"WP01": run()}) == [("flag", "WP01", None)]
    assert d(cfg, s) == []  # blocked by someone else: not ours to flag


def test_review_without_verdict_nudges_then_flags(cfg):
    s = snap(WPInfo("WP01", "in_review", []))
    r = run(role="review", agent="claude")
    assert d(cfg, s, {"WP01": r}) == [("nudge", "WP01", "claude")]
    assert d(cfg, s, {"WP01": r}, nudges={"WP01": 1}) == [("flag", "WP01", None)]


def test_review_that_died_on_the_usage_limit_is_held_not_flagged(cfg):
    # budget already spent: normally it would flag, but claude is out of quota -> hold and resume later
    s = snap(WPInfo("WP01", "in_review", []))
    r = run(role="review", agent="claude")
    assert d(cfg, s, {"WP01": r}, nudges={"WP01": 1}, limited={"claude"}) == [("hold", "WP01", "claude")]
    # first nudge is held too, so the budget is not wasted on an agent that cannot work yet
    assert d(cfg, s, {"WP01": r}, limited={"claude"}) == [("hold", "WP01", "claude")]
    # once the limit clears the normal decision resumes (here: flag, budget spent)
    assert d(cfg, s, {"WP01": r}, nudges={"WP01": 1}, limited=set()) == [("flag", "WP01", None)]


def test_ended_implement_run_is_held_while_its_agent_is_limited(cfg):
    s = snap(WPInfo("WP01", "in_progress", []))
    r = run(agent="strata")  # nudges spent -> conductor would submit on its own
    assert d(cfg, s, {"WP01": r}, nudges={"WP01": 1}, limited={"strata"}) == [("hold", "WP01", "strata")]
    assert d(cfg, s, {"WP01": r}, nudges={"WP01": 1}, limited=set()) == [("submit", "WP01", "strata")]


def test_chat_cut_off_by_the_limit_is_held_then_resumed_as_a_chat(cfg):
    cut = run(role="review", agent="claude", kind="chat", status="failed", error="usage_limit_reached")
    for lane in ("in_review", "blocked"):
        s = snap(WPInfo("WP01", lane, []))
        assert d(cfg, s, {"WP01": cut}, limited={"claude"}) == [("hold", "WP01", "claude")]
        assert d(cfg, s, {"WP01": cut}) == [("resume", "WP01", "claude")]
        assert d(cfg, s, {"WP01": cut}, healthy={"strata": True, "claude": False}) == []  # waits for health


def test_chat_that_ended_normally_still_waits_for_you_while_limited(cfg):
    s = snap(WPInfo("WP01", "in_progress", []))
    reply = run(kind="chat", summary="Which option?")
    assert d(cfg, s, {"WP01": reply}, limited={"strata"}) == [("flag", "WP01", None)]


def test_killed_run_is_flagged_even_while_the_agent_is_limited(cfg):
    s = snap(WPInfo("WP01", "in_review", []))
    r = run(role="review", agent="claude", status="killed")
    assert d(cfg, s, {"WP01": r}, limited={"claude"}) == [("flag", "WP01", None)]


def test_rejected_wp_returns_planned_and_is_reworked(cfg):
    # native rejection: move-task --to planned; spec-kitty's fix-mode prompt carries the feedback
    s = snap(WPInfo("WP01", "planned", [], cycles=1, ready=True))
    assert d(cfg, s, {"WP01": run(role="review", agent="claude")}) == [("rework", "WP01", "strata")]
    # older flow rejected to in_progress: still reworked
    s = snap(WPInfo("WP01", "in_progress", [], cycles=1))
    assert d(cfg, s, {"WP01": run(role="review", agent="claude")}) == [("rework", "WP01", "strata")]


def test_run_outcome_from_lane():
    assert run_outcome("review", "approved")["verdict"] == "approved"
    assert run_outcome("review", "planned")["verdict"] == "changes_requested"
    assert "verdict" not in run_outcome("review", "in_review")
    assert run_outcome("implement", "for_review")["status"] == "done"
    assert run_outcome("implement", "blocked")["status"] == "blocked"
    assert "status" not in run_outcome("implement", "in_progress")


def test_too_many_rejections_blocks(cfg):
    r = run(role="review", agent="claude")
    for lane in ("planned", "in_progress"):
        s = snap(WPInfo("WP01", lane, [], cycles=3, ready=True))
        assert d(cfg, s, {"WP01": r}) == [("block", "WP01", None)]
    # an Unblock forgives the earlier rejections
    s = snap(WPInfo("WP01", "planned", [], cycles=3, forgiven=3, ready=True))
    assert d(cfg, s, {"WP01": r}) == [("rework", "WP01", "strata")]


def test_external_work_is_left_alone(cfg):
    assert d(cfg, snap(WPInfo("WP03", "in_progress", ["WP02"]))) == []
    assert d(cfg, snap(WPInfo("WP03", "in_review", []))) == []


def test_unhealthy_or_full_agent_is_skipped(cfg):
    s = snap(WPInfo("WP01", "planned", [], ready=True))
    assert d(cfg, s, healthy={"strata": False, "claude": True}) == []
    assert d(cfg, s, cap={"strata": 0, "claude": 2}) == []


def test_capacity_and_shared_lane(cfg):
    s = snap(WPInfo("WP01", "planned", [], ready=True, lane_id="a"),
             WPInfo("WP02", "planned", [], ready=True, lane_id="b"))
    assert d(cfg, s) == [("implement", "WP01", "strata")]  # strata has one slot
    s = snap(WPInfo("WP01", "for_review", [], lane_id="a"), WPInfo("WP02", "for_review", [], lane_id="a"))
    assert d(cfg, s) == [("review", "WP01", "claude")]  # same worktree: one at a time
    assert d(cfg, s, busy={"a"}) == []


def test_active_and_flagged_are_skipped(cfg):
    s = snap(WPInfo("WP01", "in_progress", []), WPInfo("WP02", "planned", [], ready=True))
    assert d(cfg, s, {"WP01": run(status="running")}, flags={"WP02": {}}) == []


def test_killed_run_is_flagged(cfg):
    s = snap(WPInfo("WP01", "in_progress", []))
    assert d(cfg, s, {"WP01": run(status="killed")}) == [("flag", "WP01", None)]


def test_all_approved_completes(cfg):
    s = snap(WPInfo("WP01", "approved", []), WPInfo("WP02", "done", []))
    assert d(cfg, s) == [("complete", None, None)]


def test_parse_action_output(tmp_path):
    pf = tmp_path / "WP03-implement.md"
    pf.write_text("# Fix mode prompt")
    out = (f"✓ Claimed WP03 (agent: claude)\n\n📍 Workspace: cd /repo/.worktrees/m-lane-c\n"
           f"🔧 Fix mode — Cycle 4: focused prompt from review artifact\n\n▶▶▶ NEXT STEP: Read the full fix-mode "
           f"prompt file now:\n    cat {pf}\n\nAfter implementation, run:\n")
    info = parse_action_output(0, out, "")
    assert info["workspace_path"] == "/repo/.worktrees/m-lane-c" and info["prompt"] == "# Fix mode prompt"
    assert info["fix_mode"]
    with pytest.raises(KittyError, match="not in for_review"):
        parse_action_output(1, "Error: WP03 is not in for_review\n", "")


def test_parse_envelope():
    ok = '{"success": true, "error_code": null, "data": {"x": 1}}'
    assert parse_envelope("noise\n" + ok) == {"x": 1}
    with pytest.raises(KittyError) as e:
        parse_envelope('{"success": false, "error_code": "WP_NOT_FOUND", "data": {"message": "nope"}}')
    assert e.value.code == "WP_NOT_FOUND" and e.value.message == "nope"


def test_config_rejects_same_agent_for_both_roles(tmp_path):
    (tmp_path / ".kittify").mkdir()
    with pytest.raises(ValueError):
        Config(projects=[ProjectCfg(path=tmp_path)], agents={"a": AgentCfg(binary="claude")},
               routing=Routing(implement="a", review="a"))


def test_claude_argv_has_no_bypass_flags_and_reviewer_cannot_edit():
    ad = ClaudeAdapter(AgentCfg(binary="claude-strata"),
                       Permissions(allowed_tools=["Read", "Edit"], review_allowed_tools=["Read"]))
    impl = ad.start("implement", "p", Path("/w"), "sid").argv
    rev = ad.start("review", "p", Path("/w"), "sid").argv
    for argv in (impl, rev):
        assert not any("dangerously" in a or a == "--yolo" for a in argv)
        assert argv[0] == "claude-strata" and argv[-1] != "p"  # prompt goes on stdin
    # reviewers run in default mode: edits not explicitly allowed are refused
    assert rev[rev.index("--permission-mode") + 1] == "default"
    assert "Edit" not in rev[rev.index("--allowedTools"):]


def test_state_roundtrip(tmp_path):
    st = State(tmp_path / "db.sqlite")
    rid = st.add_run(project="p", mission="m", wp="WP01", role="review", agent="claude", meta={"cycle": 2})
    st.update_run(rid, status="succeeded", outcome={"verdict": "approved"})
    r = st.run(rid)
    assert r.info == {"cycle": 2} and r.result == {"verdict": "approved"} and not r.active
    st.add_run(project="p", mission="m", wp="WP01", role="review", kind="nudge", agent="claude")
    assert st.nudges_since_primary("p", "m", "WP01") == 1


def test_wp_subtasks_reads_frontmatter_roster(tmp_path):
    from conductor.kitty import Kitty
    tasks = tmp_path / "kitty-specs" / "m" / "tasks"
    tasks.mkdir(parents=True)
    (tasks / "WP01-x.md").write_text("---\nwork_package_id: WP01\ntitle: X\nsubtasks:\n- T001\n- T002\n---\n# body\n")
    (tasks / "WP010-y.md").write_text("---\nwork_package_id: WP010\nsubtasks:\n- T099\n---\n")
    assert Kitty().wp_subtasks(tmp_path, "m", "WP01") == ["T001", "T002"]


def test_review_prompt_lists_prior_cycles(tmp_path, cfg):
    from conductor.kitty import Kitty
    from conductor.runner import Runner
    from conductor.scheduler import Scheduler
    cfg.data_dir = tmp_path / "data"
    proj = cfg.projects[0].path
    d = proj / "kitty-specs" / "m" / "tasks" / "WP03-gen"
    d.mkdir(parents=True)
    (d / "review-cycle-1.md").write_text("old")
    st = State(tmp_path / "db")
    sch = Scheduler(cfg, tmp_path / "c.yaml", st, Kitty(), Runner(st, cfg.data_dir))
    info = {"workspace_path": "/w", "stdout": "📍 Workspace: cd /w", "prompt_path": "/tmp/p.md", "prompt": "BODY"}
    rev = sch._preamble(proj.name, "m", "WP03", "review", info)
    assert "review-cycle-1.md" in rev and rev.endswith("BODY") and "Do not run that command again" in rev
    assert "review-cycle-1.md" not in sch._preamble(proj.name, "m", "WP03", "implement", info)


def test_current_run_prefers_active_over_newer_finished(tmp_path):
    st = State(tmp_path / "db")
    a = st.add_run(project="p", mission="m", wp="WP01", role="review", agent="claude")
    b = st.add_run(project="p", mission="m", wp="WP01", role="review", agent="claude")
    st.update_run(b, status="killed")
    assert st.current_run("p", "m", "WP01").id == a
    st.update_run(a, status="succeeded")
    assert st.current_run("p", "m", "WP01").id == b


def test_one_line_activity_summary():
    from conductor.scheduler import _one_line
    assert _one_line("Done.\n\n- a\n- b\n<status>done</status>") == "Done. - a - b done"
    assert len(_one_line("x" * 2000, 100)) == 100 and _one_line(None) == ""


def test_sandbox_flags(tmp_path):
    from conductor.agents import Sandbox
    ad = ClaudeAdapter(AgentCfg(binary="claude"), Permissions(allowed_tools=["Read", "Bash(git *)"],
                                                              review_allowed_tools=["Read", "Bash(git diff *)"]))
    sb = Sandbox(read_only=[Path("/repo/kitty-specs/m")], scratch=tmp_path / "scratch" / "7")
    for role in ("implement", "review"):
        launch = ad.start(role, "p", Path("/w"), "sid", sb)
        argv = launch.argv
        assert ["--add-dir", "/repo/kitty-specs/m"] == argv[argv.index("--add-dir"):argv.index("--add-dir") + 2]
        assert str(sb.scratch) in argv
        allow = argv[argv.index("--allowedTools") + 1:]
        if role == "review":
            assert "Edit(//repo/kitty-specs/m/tasks/*/review-feedback-*.md)" in allow
            assert f"Edit(/{sb.scratch}/**)" in allow and not any(r.startswith("Write(") for r in allow)
            assert "Bash(git -C /w diff *)" in allow and not any(r.startswith("Bash(git -C *") for r in allow)
        else:
            deny = argv[argv.index("--disallowedTools") + 1:argv.index("--allowedTools")]
            assert "Edit(//repo/kitty-specs/m/**)" in deny and "Write(//repo/kitty-specs/m/**)" in deny
            assert not any(r.startswith("Bash(git -C") for r in allow)  # `git *` already covers it
        assert "Bash(spec-kitty charter context *)" in allow  # spec-kitty's WP prompts run it
        assert launch.env["TMPDIR"] == str(sb.scratch) and sb.scratch.is_dir()


def test_usage_from_rate_limit_events(tmp_path):
    from conductor import usage
    log = tmp_path / "9.jsonl"
    ev = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 4102444800,
          "unifiedWindows": {"seven_day": {"utilization": 0.53, "resetsAt": 4102444800, "status": "allowed"},
                             "five_hour": {"utilization": 0.97, "resetsAt": 4102444800, "status": "allowed"}}}}
    log.write_text('{"type":"system"}\n' + json.dumps(ev) + '\n{"type":"result"}\n')
    u = usage.latest([(9, log)])
    assert [(w.label, w.pct, w.level) for w in u.windows] == [("5h", 97, "bad"), ("7d", 53, "ok")]
    assert u.run_id == 9 and not u.limited
    ev["rate_limit_info"]["status"] = "rejected"
    log.write_text(json.dumps(ev) + "\n")
    import os
    os.utime(log, (time.time() + 5, time.time() + 5))  # new mtime: cache miss
    assert usage.latest([(9, log)]).limited
    assert usage.latest([(1, tmp_path / "missing.jsonl")]) is None


def test_usage_window_reset_since_reading():
    from conductor.usage import Window
    w = Window("five_hour", 0.99, time.time() - 60, "allowed")
    assert w.expired and w.level == "stale"
    assert not Window("five_hour", 0.99, time.time() + 60, "allowed").expired


def test_parse_claude_usage_command_output():
    from conductor.usage import parse_usage_text
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime(2026, 12, 6, 11, 50, tzinfo=ZoneInfo("Europe/Belgrade")).timestamp()
    text = ("You are currently using your subscription to power your Claude Code usage\n\n"
            "Current session: 6% used · resets Dec 6, 4:40pm (Europe/Belgrade)\n"
            "Current week (all models): 1% used · resets Dec 13, 6am (Europe/Belgrade)\n"
            "Current week (Sonnet only): 100% used · resets Dec 13, 6am (Europe/Belgrade)\n\nLast 24h · ...")
    u = parse_usage_text(text, now)
    assert [(w.label, w.pct) for w in u.windows] == [("5h", 6), ("7d", 1), ("7d sonnet", 100)]
    s = u.windows[0]
    assert datetime.fromtimestamp(s.resets_at, ZoneInfo("Europe/Belgrade")).strftime("%d %H:%M") == "06 16:40"
    # one exhausted window blocks dispatch until its reset (judged at the reading's own time, not today's)
    assert u.status == "rejected" and u.limited_at(now)
    assert not u.limited_at(u.resets_at + 1)
    assert parse_usage_text("Login required", now) is None

    # Newer output adds segments between "used" and "resets" ("1h 23m of 5h", "day 7 of 7")
    text = ("Current session: 4% used · 1h 23m of 5h · resets Dec 12, 10:20pm (Europe/Belgrade)\n"
            "Current week (all models): 84% used · day 7 of 7 · resets Dec 13, 6am (Europe/Belgrade)")
    u = parse_usage_text(text, now)
    assert [(w.label, w.pct) for w in u.windows] == [("5h", 4), ("7d", 84)]
    assert datetime.fromtimestamp(u.windows[0].resets_at, ZoneInfo("Europe/Belgrade")).strftime("%d %H:%M") == "12 22:20"


def test_notes_never_carry_issue_like_refs(monkeypatch, tmp_path):
    import subprocess
    from conductor.kitty import Kitty
    from conductor.scheduler import kitty_safe
    assert kitty_safe("run #12 (cycle 6), see #1738") == "run 12 (cycle 6), see 1738"
    seen = {}
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: seen.setdefault("argv", argv) and
                        subprocess.CompletedProcess(argv, 0, "", ""))
    Kitty().add_history(tmp_path, "m", "WP03", "claude", "Kitty Conductor run #13: approved")
    assert "Kitty Conductor run 13: approved" in seen["argv"]


def test_chat_run_waits_for_the_human(cfg):
    from conductor.scheduler import CHAT_WAITING
    chat = run(kind="chat")
    for lane in ("in_progress", "blocked"):
        acts = decide(snap(WPInfo("WP05", lane, [])), {"WP05": chat}, {}, {}, cfg, CAP, OK, set())
        assert [(a.kind, a.reason) for a in acts] == [("flag", CHAT_WAITING)]  # no nudge, no fallback submit
    # the agent handed on after the chat: business as usual
    assert d(cfg, snap(WPInfo("WP05", "for_review", [])), {"WP05": chat}) == [("review", "WP05", "claude")]


def test_service_commands_are_allowlisted():
    from conductor.services import allowed, find_url
    pats = ["npm run dev*", "npx vite*"]
    assert allowed("npm run dev", pats) and allowed("npx vite preview --port 4173", pats)
    assert not allowed("npm run dev; rm -rf ~", pats) and not allowed("bash -c 'npm run dev'", pats)
    assert not allowed("npm run dev && curl x", pats) and not allowed("npm run dev $(id)", pats)


def test_service_url_from_log(tmp_path):
    from conductor.services import find_url
    log = tmp_path / "1.log"
    log.write_text("\x1b[32m  VITE v6  ready\x1b[0m\n  ➜  Local:   \x1b[36mhttp://localhost:5173/\x1b[0m\n")
    assert find_url(log) == "http://localhost:5173/"
    log.write_text("Serving HTTP on 0.0.0.0 port 4311 (http://0.0.0.0:4311/) ...\n")
    assert find_url(log) == "http://localhost:4311/"


def test_message_resumes_agent_session_and_reopens_blocked_wp(tmp_path, cfg):
    import asyncio
    from conductor.health import Health
    from conductor.kitty import Kitty
    from conductor.runner import Runner
    from conductor.scheduler import Scheduler
    cfg.data_dir = tmp_path / "data"
    st = State(tmp_path / "db")
    sch = Scheduler(cfg, tmp_path / "c.yaml", st, Kitty(), Runner(st, cfg.data_dir))
    sch.health = {"strata": Health(True, "ok"), "claude": Health(True, "ok")}
    prev = st.add_run(project="p", mission="m", wp="WP05", role="implement", agent="strata",
                      session_id="sess-1", workspace=str(tmp_path))
    st.update_run(prev, status="succeeded")
    st.set_flag("p", "m", "WP05", "needs_human", "strata moved WP05 to blocked: owner bench")
    calls, launched = [], []

    async def fake_snapshot(project, mission):
        return snap(WPInfo("WP05", "blocked", []))
    sch.snapshot = fake_snapshot
    sch.project_path = lambda project: tmp_path
    sch.kitty.resume_blocked = lambda *a: calls.append(("resume_blocked", a[2], a[3])) or {}
    sch.kitty.add_history = lambda *a: calls.append(("history", a[4]))
    sch._launch = lambda run_id, launch: launched.append(launch) or True
    st.add_message("p", "m", "WP05", "start the dev server")
    st.add_message("p", "m", "WP05", "then wait for my playtest")
    asyncio.run(sch.deliver_messages())

    assert ("resume_blocked", "WP05", "strata") in calls  # blocked -> in_progress for the implementer
    assert "WP05" not in st.flags("p", "m")
    chat = st.latest_run("p", "m", "WP05")
    assert chat.kind == "chat" and chat.session_id == "sess-1" and chat.parent_id == prev
    argv = launched[0].argv
    assert argv[argv.index("--resume") + 1] == "sess-1"
    assert "start the dev server" in launched[0].stdin and "then wait for my playtest" in launched[0].stdin
    assert all(m["status"] == "sent" for m in st.messages(wp="WP05"))
    # a busy agent: the message waits
    st.update_run(chat.id, status="running")
    st.add_message("p", "m", "WP05", "done")
    asyncio.run(sch.deliver_messages())
    assert [m["status"] for m in st.messages(wp="WP05")][0] == "pending"


def test_messages_files_column_migrates_and_round_trips(tmp_path):
    import sqlite3
    db = tmp_path / "db"
    old = sqlite3.connect(db)
    # An old database: messages exists without the files column.
    old.executescript("""CREATE TABLE messages (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      project TEXT NOT NULL, mission TEXT NOT NULL, wp TEXT NOT NULL,
      text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', run_id INTEGER, error TEXT,
      created_at REAL NOT NULL, sent_at REAL);""")
    old.close()
    st = State(db)
    st.add_message("p", "m", "WP05", "look at this", files=[{"name": "shot.png", "path": "/x/shot.png",
                                                             "rel": "p/m/WP05/shot.png", "size": 3, "type": "image/png"}])
    row = st.messages(wp="WP05")[0]
    assert row["files"][0]["name"] == "shot.png" and row["text"] == "look at this"
    st.add_message("p", "m", "WP05", "no files here")
    assert st.messages(wp="WP05")[0]["files"] == []


def test_message_files_are_named_in_the_resumed_prompt(tmp_path, cfg):
    import asyncio
    from conductor.health import Health
    from conductor.kitty import Kitty
    from conductor.runner import Runner
    from conductor.scheduler import Scheduler
    cfg.data_dir = tmp_path / "data"
    st = State(tmp_path / "db")
    sch = Scheduler(cfg, tmp_path / "c.yaml", st, Kitty(), Runner(st, cfg.data_dir))
    sch.health = {"strata": Health(True, "ok"), "claude": Health(True, "ok")}
    prev = st.add_run(project="p", mission="m", wp="WP05", role="implement", agent="strata",
                      session_id="sess-1", workspace=str(tmp_path))
    st.update_run(prev, status="succeeded")

    async def fake_snapshot(project, mission):
        return snap(WPInfo("WP05", "in_progress", []))
    sch.snapshot = fake_snapshot
    sch.project_path = lambda project: tmp_path
    sch.kitty.add_history = lambda *a: {}
    launched = []
    sch._launch = lambda run_id, launch: launched.append(launch) or True

    up = cfg.data_dir / "uploads" / "p" / "m" / "WP05"
    up.mkdir(parents=True)
    shot = up / "shot.png"
    shot.write_bytes(b"png")
    st.add_message("p", "m", "WP05", "here is the screenshot",
                   files=[{"name": "shot.png", "path": str(shot.resolve()), "rel": "p/m/WP05/shot.png",
                           "size": 3, "type": "image/png"}])
    asyncio.run(sch.deliver_messages())

    assert "here is the screenshot" in launched[0].stdin
    assert str(shot.resolve()) in launched[0].stdin  # the agent is told the exact path to read
    assert str(up) in launched[0].argv               # and the uploads dir is added to its sandbox


def test_sandbox_lists_the_upload_dir_for_the_key(tmp_path, cfg):
    from conductor.kitty import Kitty
    from conductor.runner import Runner
    from conductor.scheduler import Scheduler
    cfg.data_dir = tmp_path / "data"
    st = State(tmp_path / "db")
    sch = Scheduler(cfg, tmp_path / "c.yaml", st, Kitty(), Runner(st, cfg.data_dir))
    sch.project_path = lambda project: tmp_path
    proj = cfg.projects[0].name
    up = cfg.data_dir / "uploads" / proj / "m" / "WP05"
    up.mkdir(parents=True)
    assert up in sch.sandbox(proj, "m", 1, "implement", key="WP05").read_only
    assert not any("uploads" in str(p) for p in sch.sandbox(proj, "m", 1, "implement").read_only)


def test_upload_message_endpoint_stores_and_serves_files(tmp_path):
    import yaml
    from fastapi.testclient import TestClient
    from conductor.web.app import create_app
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".kittify").mkdir()
    cfg_path = tmp_path / "conductor.yaml"
    cfg_path.write_text(yaml.safe_dump({
        "projects": [{"path": str(proj)}],
        "agents": {"strata": {"binary": "claude-strata"}, "claude": {"binary": "claude"}},
        "routing": {"implement": "strata", "review": "claude"},
        "data_dir": str(tmp_path / "data"),
    }))
    app = create_app(cfg_path)
    st = app.state.sched.state
    prev = st.add_run(project=proj.name, mission="m", wp="WP05", role="implement", agent="strata",
                      session_id="s", workspace=str(tmp_path))
    st.update_run(prev, status="succeeded")
    client = TestClient(app)

    r = client.post("/api/message",
                    data={"project": proj.name, "mission": "m", "wp": "WP05", "text": "see the log"},
                    files=[("files", ("note.txt", b"hello", "text/plain"))])
    assert r.status_code == 200 and r.json()["ok"]
    row = st.messages(project=proj.name, mission="m", wp="WP05")[0]
    assert row["files"][0]["name"] == "note.txt"
    stored = Path(row["files"][0]["path"])
    assert stored.read_bytes() == b"hello"
    got = client.get("/uploads/" + row["files"][0]["rel"])
    assert got.status_code == 200 and got.content == b"hello"
    assert client.get("/uploads/../../conductor.yaml").status_code in (400, 404)

    # a browser posts an empty file input as a part with filename="" and no bytes: not an attachment
    # (built by hand: httpx omits an empty filename, which is not what a browser sends)
    def browser_post(text):
        b = "BOUNDARY"
        fields = "".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
                         for k, v in {"project": proj.name, "mission": "m", "wp": "WP05", "text": text}.items())
        body = (fields + f'--{b}\r\nContent-Disposition: form-data; name="files"; filename=""\r\n'
                f'Content-Type: application/octet-stream\r\n\r\n\r\n--{b}--\r\n').encode()
        return client.post("/api/message", content=body,
                           headers={"Content-Type": f"multipart/form-data; boundary={b}"})

    r = browser_post("just text")
    assert r.status_code == 200 and r.json()["ok"]
    row = st.messages(project=proj.name, mission="m", wp="WP05")[0]  # newest first
    assert row["text"] == "just text" and not row["files"]
    r = browser_post("")
    assert not r.json()["ok"] and "empty" in r.json()["error"]
    assert len(st.messages(project=proj.name, mission="m", wp="WP05")) == 2


# ---- mission pipeline -------------------------------------------------------------------------
from conductor import pipeline as pl
from conductor.config import Gates


def st_(**kw):
    return pl.MissionStatus(**kw)


DESIGNED = dict(spec=True, plan=True, tasks=True, analysis=True, wps_total=2)


def np_(st, approvals=(), latest=None, flags=None, gates=None, limited=()):
    return pl.next_phase(st, set(approvals), gates or Gates(), latest or {}, flags or {}, set(limited))


def test_pipeline_walks_the_phases_in_order():
    assert np_(st_()).__dict__ == pl.PhaseAction("dispatch", "specify").__dict__
    a = np_(st_(spec=True, plan=True, tasks=True), approvals={"after:specify", "after:plan", "after:tasks"})
    assert (a.kind, a.phase) == ("dispatch", "analyze")
    assert np_(st_(**DESIGNED)).kind == "build"
    done = dict(DESIGNED, wps_approved=2)
    assert (np_(st_(**done)).kind, np_(st_(**done)).phase) == ("dispatch", "accept")
    merged = dict(done, wps_done=2, accepted=True)
    assert np_(st_(**merged)).phase == "mission-review"
    assert np_(st_(**merged, review_report=True)).phase == "retrospective"
    assert np_(st_(**merged, review_report=True, retrospective=True)).kind == "complete"


def test_design_gates_wait_for_approval():
    a = np_(st_(spec=True))
    assert (a.kind, a.phase, a.reason) == ("gate", "plan", "after:specify")
    assert np_(st_(spec=True), approvals={"after:specify"}).kind == "dispatch"
    a = np_(st_(spec=True, plan=True), approvals={"after:specify"})
    assert a.reason == "after:plan"
    # a mission already past a gate (designed outside the conductor) is not stopped by it
    assert np_(st_(**DESIGNED)).kind == "build"


def test_merge_gate_after_accept():
    accepted = dict(DESIGNED, wps_approved=2, accepted=True)
    a = np_(st_(**accepted))
    assert (a.kind, a.phase, a.reason) == ("gate", "merge", "before:merge")
    assert (np_(st_(**accepted), approvals={"before:merge"}).kind) == "dispatch"
    # fully autonomous config: no gates at all
    free = Gates(pause_after=[], pause_before=[])
    assert np_(st_(spec=True), gates=free).kind == "dispatch"


def test_questions_and_ended_runs_wait_for_the_human():
    r = run(role="specify", wp="specify", agent="claude")
    a = np_(st_(), latest={"specify": r})
    assert (a.kind, a.phase) == ("flag", "specify")  # stopped to ask: no auto-nudge
    assert np_(st_(), latest={"specify": run(role="specify", status="running")}).kind == "wait"
    d = np_(st_(spec=True, open_decisions=[{"decision_id": "X", "origin": "plan"}]), approvals={"after:specify"})
    assert (d.kind, d.phase) == ("flag", "plan")
    assert np_(st_(), latest={"specify": r}, flags={"specify": {"reason": "r"}}).kind == "wait"


def test_phase_routing_and_no_push(tmp_path):
    from conductor.config import Routing
    rt = Routing(implement="strata", review="claude")
    assert rt.for_phase("specify") == "claude" and rt.for_phase("retrospective") == "claude"
    ad = ClaudeAdapter(AgentCfg(binary="claude"), Permissions())
    for role in ("implement", "review", "specify", "accept", "merge"):
        argv = ad.start(role, "p", Path("/w"), "sid").argv
        deny = argv[argv.index("--disallowedTools") + 1:argv.index("--allowedTools")]
        assert "Bash(git push*)" in deny
        assert ("Bash(spec-kitty merge*)" in deny) == (role != "merge")


def test_draft_adoption_moves_everything_to_the_slug(tmp_path):
    st = State(tmp_path / "db")
    did = st.add_draft("p", "add mul", "claude", ["old-mission"])
    rid = st.add_run(project="p", mission=f"draft-{did}", wp="specify", role="specify", agent="claude")
    st.add_message("p", f"draft-{did}", "specify", "yes, integers only")
    st.set_flag("p", f"draft-{did}", "specify", "needs_human", "waiting")
    st.adopt_draft(did, "p", "mul-01ABC")
    assert st.run(rid).mission == "mul-01ABC"
    assert st.messages(mission="mul-01ABC")[0]["text"] == "yes, integers only"
    assert "specify" in st.flags("p", "mul-01ABC")
    assert st.drafts(pending=True) == [] and st.drafts()[0]["mission"] == "mul-01ABC"


def test_no_gate_or_dispatch_while_any_phase_agent_works():
    # spec.md already exists (scaffold or mid-interview) while the specify agent is still running
    busy = run(role="specify", wp="specify", agent="claude", status="running")
    a = np_(st_(spec=True), latest={"specify": busy, "plan": None})
    assert (a.kind, a.phase) == ("wait", "specify")


def test_unconfirmed_phase_flags_when_ungated_and_warns_when_gated():
    free = Gates(pause_after=[], pause_before=[])
    a = np_(st_(spec=True, unconfirmed={"specify"}), gates=free)
    assert (a.kind, a.phase) == ("flag", "specify")
    assert np_(st_(spec=True), gates=free).kind == "dispatch"
    assert np_(st_(spec=True, unconfirmed={"specify"})).reason == "after:specify"  # your gate decides


def test_accept_waits_for_a_wp_run_still_finishing():
    approved = dict(DESIGNED, wps_approved=2)
    reviewer = run(role="review", agent="claude", status="running")
    a = np_(st_(**approved), latest={"build": reviewer})
    assert a.kind == "wait"


def test_mission_is_done_only_when_no_agent_is_still_working():
    everything = dict(DESIGNED, wps_approved=2, wps_done=2, accepted=True, review_report=True, retrospective=True)
    still = run(role="mission-review", wp="mission-review", status="running")
    assert np_(st_(**everything), latest={"mission-review": still}).kind == "wait"
    assert np_(st_(**everything)).kind == "complete"


def test_draft_is_adopted_after_specify_and_follows_a_recreated_mission(tmp_path, cfg):
    import asyncio
    from conductor.kitty import Kitty
    from conductor.runner import Runner
    from conductor.scheduler import Scheduler
    cfg.data_dir = tmp_path / "data"
    st = State(tmp_path / "db")
    sch = Scheduler(cfg, tmp_path / "c.yaml", st, Kitty(), Runner(st, cfg.data_dir))
    proj = cfg.projects[0].name
    sch.project_path = lambda project: tmp_path
    sch.kitty.meta = lambda path, slug: {"created_at": {"m-coord": "1", "m-lanes": "2"}.get(slug, "")}
    did = st.add_draft(proj, "add mul", "claude", ["old"])
    rid = st.add_run(project=proj, mission=f"draft-{did}", wp="specify", role="specify", agent="claude")
    sch.missions = {proj: [{"mission_slug": "old"}, {"mission_slug": "m-coord"}]}
    asyncio.run(sch.draft_step(st.drafts()[0]))
    assert st.drafts()[0]["mission"] is None  # specify still running: don't adopt mid-run
    st.update_run(rid, status="succeeded")
    asyncio.run(sch.draft_step(st.drafts()[0]))
    assert st.drafts()[0]["mission"] == "m-coord" and st.run(rid).mission == "m-coord"
    # the agent deleted m-coord and recreated the mission as m-lanes
    sch.missions = {proj: [{"mission_slug": "old"}, {"mission_slug": "m-lanes"}]}
    asyncio.run(sch.draft_step(st.drafts()[0]))
    assert st.drafts()[0]["mission"] == "m-lanes" and st.run(rid).mission == "m-lanes"


def test_phase_complete_without_artifact_says_so_not_waiting_for_you():
    merged = dict(DESIGNED, wps_approved=2, wps_done=2, accepted=True)
    r = run(role="mission-review", wp="mission-review", agent="claude", kind="chat", summary="done.\n\nPHASE COMPLETE")
    a = np_(st_(**merged), latest={"mission-review": r})
    assert (a.kind, a.phase) == ("flag", "mission-review")
    assert "says Review is complete" in a.reason and a.reason != pl.CHAT_WAITING
    plain = run(role="mission-review", wp="mission-review", agent="claude", kind="chat", summary="Which option?")
    assert np_(st_(**merged), latest={"mission-review": plain}).reason == pl.CHAT_WAITING


def test_phase_run_cut_off_by_the_limit_is_held_then_resumed():
    merged = dict(DESIGNED, wps_approved=2, wps_done=2, accepted=True)
    cut = run(id=7, role="mission-review", wp="mission-review", agent="claude", status="failed",
              error="usage_limit_reached")
    a = np_(st_(**merged), latest={"mission-review": cut}, limited={"claude"})
    assert (a.kind, a.phase, a.run_id) == ("hold", "mission-review", 7)
    a = np_(st_(**merged), latest={"mission-review": cut})
    assert (a.kind, a.phase, a.run_id) == ("resume", "mission-review", 7)
    # an agent that stopped to ask is still the human's, limit or not
    asked = run(role="mission-review", wp="mission-review", agent="claude", summary="Which option?")
    assert np_(st_(**merged), latest={"mission-review": asked}, limited={"claude"}).kind == "flag"
    killed = run(role="mission-review", wp="mission-review", agent="claude", status="killed",
                 error="usage_limit_reached")
    assert np_(st_(**merged), latest={"mission-review": killed}).kind == "flag"


def test_unconfirmed_phase_cut_off_by_the_limit_resumes_unless_approved():
    free = Gates(pause_after=[], pause_before=[])
    cut = run(id=3, role="specify", wp="specify", agent="claude", status="failed", error="usage_limit_reached")
    st = st_(spec=True, unconfirmed={"specify"})
    assert np_(st, latest={"specify": cut}, gates=free, limited={"claude"}).kind == "hold"
    assert (np_(st, latest={"specify": cut}).kind, np_(st, latest={"specify": cut}).phase) == ("resume", "specify")
    assert np_(st, approvals={"after:specify"}, latest={"specify": cut}).kind == "dispatch"


def test_design_artifact_staleness_moves_the_mission_back():
    st = st_(**DESIGNED)
    assert pl.phase_done("tasks", st) and pl.phase_done("analyze", st)
    # plan.md edited after tasks were finalized: tasks must run again
    stale_t = st_(**DESIGNED, plan_mtime=10.0, tasks_mtime=5.0)
    assert not pl.phase_done("tasks", stale_t) and pl.current_phase(stale_t) == "tasks"
    # plan.md or tasks.md edited after the analysis report: analyze must run again
    stale_a = st_(**DESIGNED, plan_mtime=8.0, tasks_mtime=10.0, analysis_mtime=5.0)
    assert not pl.phase_done("analyze", stale_a) and pl.current_phase(stale_a) == "analyze"
    stale_a2 = st_(**DESIGNED, plan_mtime=4.0, tasks_mtime=9.0, analysis_mtime=5.0)
    assert not pl.phase_done("analyze", stale_a2)
    # equal mtimes and a newest report are fresh; a remediation that re-ran analyze is fresh again
    assert pl.phase_done("analyze", st_(**DESIGNED, plan_mtime=5.0, tasks_mtime=5.0, analysis_mtime=5.0))
    fixed = st_(**DESIGNED, plan_mtime=8.0, tasks_mtime=10.0, analysis_mtime=12.0)
    assert pl.phase_done("tasks", fixed) and pl.phase_done("analyze", fixed)


def test_stale_phase_redispatches_ignoring_the_old_run():
    ok = run(id=5, role="analyze", wp="analyze", agent="claude", summary="PHASE COMPLETE")
    st = st_(**DESIGNED, plan_mtime=8.0, tasks_mtime=10.0, analysis_mtime=5.0)
    # the old succeeded run predates the doc change: dispatch a fresh analyze instead of flagging it
    assert (np_(st, approvals={"after:tasks"}, latest={"analyze": ok}).kind,
            np_(st, approvals={"after:tasks"}, latest={"analyze": ok}).phase) == ("dispatch", "analyze")
    # a failed re-run does not loop: it flags for the human instead
    bad = run(id=6, role="analyze", wp="analyze", agent="claude", status="failed", error="boom")
    assert np_(st, approvals={"after:tasks"}, latest={"analyze": bad}).kind == "flag"
    # stale tasks re-dispatch too (gate: after:plan)
    st_t = st_(**DESIGNED, plan_mtime=10.0, tasks_mtime=5.0)
    t_ok = run(id=7, role="tasks", wp="tasks", agent="claude", summary="PHASE COMPLETE")
    assert (np_(st_t, approvals={"after:plan"}, latest={"tasks": t_ok}).kind,
            np_(st_t, approvals={"after:plan"}, latest={"tasks": t_ok}).phase) == ("dispatch", "tasks")
    # not stale: the mission is in build
    assert np_(st_(**DESIGNED)).kind == "build"


def test_a_succeeded_re_run_refreshes_staleness_even_if_it_writes_nothing():
    # Remediation edits plan.md after tasks were finalized; the tasks re-run only verifies (it
    # changes no files, so tasks.md keeps its old mtime). The succeeded run is the newer baseline,
    # so tasks is fresh and the conductor must not dispatch it again — no re-run loop.
    st = st_(**DESIGNED, plan_mtime=10.0, tasks_mtime=5.0, tasks_run_at=11.0, analysis_mtime=11.0)
    assert pl.phase_done("tasks", st)
    assert np_(st, approvals={"after:plan"}).kind == "build"
    # analyze is refreshed by its own succeeded run too
    st_a = st_(**DESIGNED, plan_mtime=8.0, tasks_mtime=10.0, analysis_mtime=5.0, analyze_run_at=11.0)
    assert pl.phase_done("analyze", st_a)
    # a run that started before the doc edit (its result already covers the old doc) refreshes nothing
    assert not pl.phase_done("tasks", st_(**DESIGNED, plan_mtime=10.0, tasks_mtime=5.0, tasks_run_at=9.0))
    assert not pl.phase_done("analyze", st_(**DESIGNED, plan_mtime=10.0, analysis_mtime=5.0, analyze_run_at=9.0))


def test_limit_cut_fix_chat_holds_before_a_stale_rerun():
    # analyze is stale (docs changed) but the fix chat that edits them was cut off by the limit:
    # the fix chat resumes first, and only then does the stale analyze re-run
    cut = run(id=9, role="plan", wp="plan", kind="chat", agent="claude", status="failed",
              error="usage_limit_reached")
    ok = run(id=5, role="analyze", wp="analyze", agent="claude", summary="PHASE COMPLETE")
    st = st_(**DESIGNED, plan_mtime=8.0, tasks_mtime=10.0, analysis_mtime=5.0)
    latest = {"plan": cut, "analyze": ok}
    a = np_(st, approvals={"after:tasks"}, latest=latest, limited={"claude"})
    assert (a.kind, a.phase, a.run_id) == ("hold", "plan", 9)
    a = np_(st, approvals={"after:tasks"}, latest=latest)
    assert (a.kind, a.phase, a.run_id) == ("resume", "plan", 9)
    # once the fix chat completed, the stale analyze re-dispatches
    newer = run(id=10, role="plan", wp="plan", kind="chat", agent="claude", summary="fixed")
    a = np_(st, approvals={"after:tasks"}, latest={"plan": newer, "analyze": ok})
    assert (a.kind, a.phase) == ("dispatch", "analyze")


def test_build_waits_for_a_limit_cut_answer_chat():
    # answering a Decision Moment ("fix the findings, then build") spawns a phase chat; if the usage limit
    # cut it off, the build must not start past the unfinished answer: held, then resumed as a chat
    cut = run(id=9, role="plan", wp="plan", kind="chat", agent="claude", status="failed",
              error="usage_limit_reached")
    st = st_(**DESIGNED)
    a = np_(st, latest={"plan": cut}, limited={"claude"})
    assert (a.kind, a.phase, a.run_id) == ("hold", "plan", 9)
    a = np_(st, latest={"plan": cut})
    assert (a.kind, a.phase, a.run_id) == ("resume", "plan", 9)
    # the earliest cut answer chat holds first, so later phases resume in order
    a = np_(st, latest={"plan": cut, "analyze": run(id=10, role="analyze", wp="analyze", kind="chat",
                                                    agent="claude", status="failed",
                                                    error="usage_limit_reached")}, limited={"claude"})
    assert (a.kind, a.phase, a.run_id) == ("hold", "plan", 9)
    # a chat that ended normally, a human stop, or a non-chat run does not hold the build
    replied = run(id=11, role="plan", wp="plan", kind="chat", agent="claude", summary="done")
    killed = run(id=12, role="plan", wp="plan", kind="chat", agent="claude", status="killed",
                 error="usage_limit_reached")
    primary = run(id=13, role="plan", wp="plan", status="failed", error="usage_limit_reached")
    for r in (replied, killed, primary):
        assert np_(st, latest={"plan": r}).kind == "build"
    # once a newer run replaced the cut chat (human retried or answered again), the build proceeds
    newer = run(id=14, role="plan", wp="plan", kind="chat", agent="claude")
    assert np_(st, latest={"plan": newer}).kind == "build"


def test_planned_wp_retries_a_limit_cut_chat_before_implementing(cfg):
    cut = run(id=9, role="implement", wp="WP01", kind="chat", agent="strata", status="failed",
              error="usage_limit_reached")
    s = snap(WPInfo("WP01", "planned", [], ready=True))
    assert d(cfg, s, latest={"WP01": cut}, limited={"strata"}) == [("hold", "WP01", "strata")]
    assert d(cfg, s, latest={"WP01": cut}) == [("resume", "WP01", "strata")]
    # a chat that ended normally does not stop the implementer
    replied = run(id=10, role="implement", wp="WP01", kind="chat", agent="strata", summary="ok")
    assert d(cfg, s, latest={"WP01": replied}) == [("implement", "WP01", "strata")]


def test_limit_cut_is_recorded_on_the_run(tmp_path):
    from conductor.runner import Runner
    st = State(tmp_path / "db")
    rid = st.add_run(project="p", mission="m", wp="WP01", role="review", agent="claude")
    runner = Runner(st, tmp_path / "data")
    runner.log_path(rid).write_text(json.dumps({
        "type": "result", "is_error": True, "subtype": "success", "api_error": "usage_limit_reached",
        "result": "You've hit your 5-hour limit"}) + "\n")
    runner._finish(rid, 0, "succeeded")
    r = st.run(rid)
    assert r.status == "failed" and r.hit_limit


def test_hand_written_mission_review_counts(tmp_path):
    k = Kitty.__new__(Kitty)
    k.mission_dir = lambda project, mission: tmp_path
    assert not k.review_report(tmp_path, "m").exists()
    (tmp_path / "mission-review.md").write_text("# report")
    assert k.review_report(tmp_path, "m").name == "mission-review.md"
    (tmp_path / "mission-review-report.md").write_text("verdict")
    assert k.review_report(tmp_path, "m").name == "mission-review-report.md"


def test_has_python_reads_tracked_sources(tmp_path):
    import subprocess
    git = lambda *a: subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)
    git("init", "-q")
    (tmp_path / "game.js").write_text("export {}")
    git("add", ".")
    assert not Kitty.has_python(tmp_path)
    (tmp_path / "tool.py").write_text("x = 1")
    git("add", ".")
    assert Kitty.has_python(tmp_path)
    assert Kitty.has_python(tmp_path / "missing")  # unknown: keep the spec-kitty review path


def test_mission_review_prompt_without_python():
    from conductor import pipeline as pl
    plain = pl.phase_prompt("mission-review", "m", python=False)
    assert "kitty-specs/m/mission-review.md" in plain and "do not run `spec-kitty review`" in plain
    assert pl.phase_prompt("mission-review", "m") == pl.COMMAND["mission-review"].format(mission="m", brief="")
    assert pl.phase_prompt("plan", "m", python=False) == "/spec-kitty.plan --mission m"


def test_spec_kitty_health_needs_pytest_in_its_own_python(tmp_path, monkeypatch):
    from conductor import health
    import sys
    good = tmp_path / "sk-good"
    good.write_text(f"#!{sys.executable}\nprint('hi')\n"); good.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert health.interpreter("sk-good") == sys.executable
    assert health.check_spec_kitty("sk-good").ok  # the test venv has pytest
    bad_py = tmp_path / "python-nopytest"
    bad_py.write_text("#!/bin/sh\nexit 1\n"); bad_py.chmod(0o755)
    bad = tmp_path / "sk-bad"
    bad.write_text(f"#!{bad_py}\n"); bad.chmod(0o755)
    h = health.check_spec_kitty("sk-bad")
    assert not h.ok and "pytest" in h.detail
    assert not health.check_spec_kitty("missing-binary").ok


def test_local_model_health_probes_its_server(tmp_path, monkeypatch):
    from conductor import health

    def binary(name):
        b = tmp_path / name
        b.write_text("#!/bin/sh\n"); b.chmod(0o755)
        return b
    binary("claude-maya")
    binary("claude-strata")
    monkeypatch.setenv("PATH", str(tmp_path))

    class Resp:
        def __init__(self, payload): self.payload = payload
        def json(self): return self.payload

    def fake_get(url, timeout=None):
        fake_get.url = url
        return Resp({"data": [{"id": "deepseek-v4.1-flash", "status": {"value": "loaded"}}]})
    monkeypatch.setattr(health.httpx, "get", fake_get)
    h = health.check(AgentCfg(binary="claude-maya", health="maya"))
    assert h.ok and "deepseek" in h.detail and fake_get.url.endswith("/v1/models")

    monkeypatch.setattr(health.httpx, "get", lambda url, timeout=None: Resp({"data": []}))
    assert not health.check(AgentCfg(binary="claude-maya", health="maya")).ok

    def down(url, timeout=None):
        raise RuntimeError("connection refused")
    monkeypatch.setattr(health.httpx, "get", down)
    assert not health.check(AgentCfg(binary="claude-maya", health="maya")).ok

    # claude-strata still reads its own discovery endpoint
    monkeypatch.setattr(health.httpx, "get", lambda url, timeout=None: Resp(
        {"instances": [{"id": 1, "status": "ready", "apiModelId": "qwen"}]}))
    h = health.check(AgentCfg(binary="claude-strata", health="strata"))
    assert h.ok and "qwen" in h.detail


def test_phase_notes_steer_around_refused_command_forms(tmp_path):
    ad = ClaudeAdapter(AgentCfg(binary="claude"), Permissions())
    for role in ("implement", "mission-review"):
        argv = ad.start(role, "p", Path("/w"), "sid").argv
        note = argv[argv.index("--append-system-prompt") + 1]
        assert "git -C" in note and "{shell}" not in note
    from conductor.agents import Sandbox
    sb = Sandbox(read_only=[tmp_path / "reviews"], scratch=tmp_path / "s")
    argv = ad.start("mission-review", "p", Path("/w"), "sid", sb).argv
    assert str(tmp_path / "reviews") in argv
    deny = argv[argv.index("--disallowedTools") + 1:argv.index("--allowedTools")]
    assert f"Write(/{tmp_path / 'reviews'}/**)" in deny


def test_blank_template_is_not_a_written_spec(tmp_path):
    f = tmp_path / "spec.md"
    assert not pl.written(f)
    f.write_text("# Mission Specification: [MISSION NAME]\n<!-- Replace [MISSION NAME] -->\n**Created**: [DATE]\n")
    assert not pl.written(f)
    f.write_text("# Research Plan: [RESEARCH QUESTION]\n")
    assert not pl.written(f)
    f.write_text("# Mission Specification: Readable game modules\n**Created**: 2026-12-06\nSee [DATE] note.\n")
    assert pl.written(f)


def test_recommended_option_and_hidden_markers():
    from conductor.web.app import recommended_option, with_html
    opts = ["a", "b", "c", "d", "Other"]
    assert recommended_option("I recommend **B**. It makes", opts) == 1
    assert recommended_option("- **A.** one\n- **C.** three *(I recommend this.)*\n", opts) == 2
    assert recommended_option("I recommend a smaller scope", opts) is None
    assert recommended_option("I recommend **F**", opts) is None
    html = with_html({"kind": "text", "text": "Pick one.\n\nWAITING_FOR_DISCOVERY_INPUT"})["html"]
    assert "WAITING_FOR" not in html and "Pick one" in html
    assert "PHASE COMPLETE" in with_html({"kind": "text", "text": "Done.\n\nPHASE COMPLETE"})["html"]


def test_bulk_edit_inference_refusal_becomes_an_acknowledgeable_flag(tmp_path):
    from conductor.scheduler import BULK_EDIT_FLAG, bulk_edit_reason, refusal
    msg = ("readable-game-modules (target for this mission)\nCreating workspace for WP01...\n\n"
           "╭──────── Bulk Edit Inference Warning ────────╮\n"
           "│ This mission's spec contains language suggesting a bulk edit (score: 5/4): │\n"
           "│   Matched: 'bulk edit' (3pt), 'rename' (2pt), 'change' (1pt) │\n"
           "│ If it is NOT, re-run with --acknowledge-not-bulk-edit to suppress. │\n╰─────╯")
    reason = bulk_edit_reason(msg, "WP01")
    assert reason.startswith(BULK_EDIT_FLAG) and "'bulk edit'" not in reason and "bulk edit, rename, change" in reason
    assert bulk_edit_reason("WP01 is already claimed", "WP01") is None
    clean = refusal(msg)
    assert "│" not in clean and "╭" not in clean and "--acknowledge-not-bulk-edit" in clean

    # The acknowledgement reaches spec-kitty on implement claims only (review has no such option).
    seen = []
    fake = tmp_path / "spec-kitty"
    fake.write_text("#!/bin/sh\necho \"$@\" >> " + str(tmp_path / "args") + "\nexit 1\n")
    fake.chmod(0o755)
    k = Kitty(str(fake))
    for role in ("implement", "review"):
        try:
            k.action(tmp_path, "m", "WP01", role, "claude", not_bulk_edit=True)
        except Exception:
            pass
    seen = (tmp_path / "args").read_text().splitlines()
    assert seen[0].endswith("--acknowledge-not-bulk-edit") and "acknowledge" not in seen[1]


def test_dispatch_flags_bulk_edit_and_passes_the_acknowledgement(tmp_path, cfg):
    import asyncio
    from conductor.kitty import KittyError
    from conductor.runner import Runner
    from conductor.scheduler import BULK_EDIT_FLAG, NOT_BULK_EDIT, Scheduler
    cfg.data_dir = tmp_path / "data"
    st = State(tmp_path / "db")
    calls = []

    class FakeKitty(Kitty):
        def action(self, project, mission, wp, role, agent, timeout=1800, not_bulk_edit=False):
            calls.append(not_bulk_edit)
            raise KittyError("ACTION_FAILED", "Bulk Edit Inference Warning │ Matched: 'rename' (2pt) │")

    sch = Scheduler(cfg, tmp_path / "c.yaml", st, FakeKitty(), Runner(st, cfg.data_dir))
    proj = cfg.projects[0].name
    assert asyncio.run(sch.implement(proj, "m", "WP01", "claude")) is None
    assert st.flags(proj, "m")["WP01"]["reason"].startswith(BULK_EDIT_FLAG)
    asyncio.run(sch.acknowledge_not_bulk_edit(proj, "m"))
    assert "WP01" not in st.flags(proj, "m") and NOT_BULK_EDIT in st.approvals(proj, "m")
    asyncio.run(sch.implement(proj, "m", "WP01", "claude"))
    assert calls == [False, True]


def test_run_adopted_across_restart_is_judged_by_its_log(tmp_path):
    from conductor.runner import Runner
    st = State(tmp_path / "db")
    rn = Runner(st, tmp_path)
    done = st.add_run(project="p", mission="m", wp="WP01", role="implement", kind="primary", agent="claude")
    gone = st.add_run(project="p", mission="m", wp="WP02", role="implement", kind="primary", agent="claude")
    for rid in (done, gone):
        st.update_run(rid, pid=2 ** 22 + 12345)  # a pid that isn't running, started by an earlier conductor
    rn.log_path(done).parent.mkdir(parents=True, exist_ok=True)
    rn.log_path(done).write_text('{"type":"result","is_error":false,"result":"WP01 handed to review","total_cost_usd":1}\n')
    rn.log_path(gone).write_text('{"type":"assistant","message":{"content":[]}}\n')
    assert sorted(rn.reap(60)) == sorted([done, gone])
    assert st.run(done).status == "succeeded" and st.run(done).summary == "WP01 handed to review"
    assert st.run(gone).status == "lost"


def test_header_pills_hide_down_local_models_and_keep_claude_last():
    import re as _re
    from jinja2 import Environment, FileSystemLoader
    from conductor.health import Health, LOCAL_MODELS
    from conductor.config import Config
    env = Environment(loader=FileSystemLoader(str(Path(__file__).parent.parent / "conductor/web/templates")))
    env.filters.update(ago=lambda t: "now", clock=lambda t: "00:00")
    env.globals["local_models"] = LOCAL_MODELS
    cfg = Config.model_construct(agents={
        "claude-strata": AgentCfg(binary="claude-strata", health="strata"),
        "claude": AgentCfg(binary="claude"),
        "claude-maya": AgentCfg(binary="claude-maya", health="maya")})
    health = {"claude-strata": Health(True, "Strata: qwen"), "claude": Health(False, "usage limit reached"),
              "claude-maya": Health(False, "Project Maya server not running")}
    html = env.get_template("_health.html").render(cfg=cfg, health=health, usage={}, usage_next_at=0,
                                                   spec_kitty_health=Health(False, "pytest missing"))
    names = _re.findall(r'class="pill[^"]*"[^>]*>([\w-]+) ·', html)
    assert names == ["claude-strata", "spec-kitty", "claude"]  # maya is down: hidden; claude last even when bad


def test_agent_pill_hidden_when_out_of_quota():
    import re as _re
    import time
    from jinja2 import Environment, FileSystemLoader
    from conductor.health import Health, LOCAL_MODELS
    from conductor.config import Config
    from conductor.usage import Usage, Window
    env = Environment(loader=FileSystemLoader(str(Path(__file__).parent.parent / "conductor/web/templates")))
    env.filters.update(ago=lambda t: "now", clock=lambda t: "00:00")
    env.globals["local_models"] = LOCAL_MODELS
    cfg = Config.model_construct(agents={"claude": AgentCfg(binary="claude"), "claude-maya": AgentCfg(binary="claude-maya")})
    now = time.time()
    usage = {
        # claude: weekly window rejected at 100%, but its 5h window still reads 98% — out of quota anyway
        "claude": Usage([Window("five_hour", 0.98, now + 3600, "allowed_warning"),
                         Window("seven_day", 1.0, now + 2 * 3600, "rejected")], "rejected", now + 2 * 3600, now),
        "claude-maya": Usage([Window("seven_day", 0.99, now + 3600, "allowed_warning")], "allowed", now + 3600, now),
    }
    health = {"claude": Health(False, "usage limit reached"), "claude-maya": Health(True, "ready")}
    html = env.get_template("_health.html").render(cfg=cfg, health=health, usage=usage, usage_next_at=0,
                                                   spec_kitty_health=Health(True, "ok"))
    names = _re.findall(r'class="pill[^"]*"[^>]*>([\w-]+) ·', html)
    assert names == ["claude-maya"]  # the out-of-quota agent gets no pill; the other keeps its usage bar
    assert usage["claude"].hide_pill and not usage["claude-maya"].hide_pill
    # every window at 100% hides the pill even without a rejected reading
    full = Usage([Window("seven_day", 1.0, now + 3600, "allowed")], "allowed", now + 3600, now)
    assert full.hide_pill
    # a rejected reading whose reset time has passed is stale, not out of quota: pill stays
    passed = Usage([Window("seven_day", 1.0, now - 60, "rejected")], "rejected", now - 60, now)
    assert not passed.limited and not passed.hide_pill


def test_empty_turn_run_is_failed_not_succeeded(tmp_path):
    from conductor.runner import Runner
    st = State(tmp_path / "db")
    runner = Runner(st, tmp_path)
    empty = st.add_run(project="p", mission="m", wp="WP01", role="implement", kind="primary", agent="strata")
    tool = st.add_run(project="p", mission="m", wp="WP02", role="implement", kind="primary", agent="strata")
    text = st.add_run(project="p", mission="m", wp="WP03", role="implement", kind="primary", agent="strata")
    runner.log_path(empty).write_text(
        json.dumps({"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "x"}]}}) + "\n")
    runner.log_path(tool).write_text(
        json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {}}]}}) + "\n")
    runner.log_path(text).write_text(json.dumps({"type": "result", "is_error": False, "result": "WP03 done"}) + "\n")
    # exit-0 paths through _finish, mirroring reap(): the empty run is failed with an explanation
    for rid in (empty, tool, text):
        err = runner._empty_error(rid)
        runner._finish(rid, 0, "failed" if err else "succeeded", err)
    assert st.run(empty).status == "failed" and "empty turn" in st.run(empty).error
    assert st.run(tool).status == "succeeded"
    assert st.run(text).status == "succeeded" and st.run(text).summary == "WP03 done"


def test_missing_or_empty_log_counts_as_an_empty_turn(tmp_path):
    # reap() only judges ended runs, and an exited agent that left nothing behind is the empty turn
    from conductor.runner import Runner
    st = State(tmp_path / "db")
    runner = Runner(st, tmp_path)
    missing = st.add_run(project="p", mission="m", wp="WP01", role="review", kind="nudge", agent="claude")
    empty_log = st.add_run(project="p", mission="m", wp="WP02", role="review", kind="nudge", agent="claude")
    runner.log_path(empty_log).write_text("")
    assert "empty turn" in runner._empty_error(missing)  # the run never even wrote a log
    assert "empty turn" in runner._empty_error(empty_log)
