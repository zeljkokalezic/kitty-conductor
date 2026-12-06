import json
import time
from pathlib import Path

import pytest

from conductor.agents import ClaudeAdapter, parse_outcome
from conductor.config import AgentCfg, Config, Limits, Permissions, ProjectCfg, Routing
from conductor.kitty import KittyError, parse_envelope
from conductor.scheduler import Snapshot, WPInfo, decide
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


def run(id=1, role="implement", status="succeeded", kind="primary", agent="strata", outcome=None, wp="WP01"):
    return Run(id=id, project="p", mission="m", wp=wp, role=role, kind=kind, parent_id=None, agent=agent,
               status=status, pid=1, session_id="s", workspace="/w", prompt_file=None, log_path=None, cmd=None,
               exit_code=0, cost_usd=None, summary=None, error=None,
               outcome=json.dumps(outcome) if outcome else None, meta=None, started_at=time.time(), ended_at=None)


def snap(*wps):
    return Snapshot("p", "m", list(wps), {}, 0.0)


CAP = {"strata": 1, "claude": 2}
OK = {"strata": True, "claude": True}


def d(cfg, s, latest=None, nudges=None, flags=None, cap=CAP, healthy=OK, busy=()):
    return [(a.kind, a.wp, a.agent) for a in decide(s, latest or {}, nudges or {}, flags or {}, cfg, cap, healthy, set(busy))]


def test_ready_planned_goes_to_implementer(cfg):
    assert d(cfg, snap(WPInfo("WP01", "planned", [], ready=True))) == [("implement", "WP01", "strata")]


def test_not_ready_waits(cfg):
    assert d(cfg, snap(WPInfo("WP02", "planned", ["WP01"], ready=False), WPInfo("WP01", "in_progress", []))) == []


def test_for_review_goes_to_reviewer(cfg):
    s = snap(WPInfo("WP01", "for_review", []))
    assert d(cfg, s, {"WP01": run(outcome={"status": "done"})}) == [("review", "WP01", "claude")]


def test_implementer_done_is_submitted(cfg):
    s = snap(WPInfo("WP01", "in_progress", []))
    assert d(cfg, s, {"WP01": run(outcome={"status": "done"})}) == [("submit", "WP01", "strata")]


def test_implementer_blocked_blocks(cfg):
    s = snap(WPInfo("WP01", "in_progress", []))
    assert d(cfg, s, {"WP01": run(outcome={"status": "blocked", "reason": "x"})}) == [("block", "WP01", None)]


def test_no_tag_nudges_once_then_flags(cfg):
    s = snap(WPInfo("WP01", "in_progress", []))
    assert d(cfg, s, {"WP01": run()}) == [("nudge", "WP01", "strata")]
    assert d(cfg, s, {"WP01": run(kind="nudge")}, nudges={"WP01": 1}) == [("flag", "WP01", None)]


def test_reviewer_verdict_is_recorded(cfg):
    s = snap(WPInfo("WP01", "in_review", []))
    r = run(role="review", agent="claude", outcome={"verdict": "approved", "feedback": "ok"})
    assert d(cfg, s, {"WP01": r}) == [("verdict", "WP01", "claude")]


def test_rejection_goes_back_to_implementer(cfg):
    s = snap(WPInfo("WP01", "in_progress", [], cycles=1))
    r = run(role="review", agent="claude", outcome={"verdict": "changes_requested", "feedback": "fix"})
    assert d(cfg, s, {"WP01": r}) == [("rework", "WP01", "strata")]


def test_too_many_rejections_blocks(cfg):
    s = snap(WPInfo("WP01", "in_progress", [], cycles=3))
    r = run(role="review", agent="claude", outcome={"verdict": "changes_requested"})
    assert d(cfg, s, {"WP01": r}) == [("block", "WP01", None)]
    # an Unblock forgives the earlier rejections
    s = snap(WPInfo("WP01", "planned", [], cycles=3, forgiven=3, ready=True))
    assert d(cfg, s, {"WP01": r}) == [("implement", "WP01", "strata")]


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


def test_parse_outcome():
    assert parse_outcome("implement", "all good\n<status>done</status>") == {"status": "done", "reason": ""}
    assert parse_outcome("implement", "<status>blocked</status><reason>no npm</reason>")["reason"] == "no npm"
    assert parse_outcome("implement", "I think I'm done") == {}
    out = parse_outcome("review", "<verdict>changes_requested</verdict>\n<feedback>\n- fix X\n</feedback>")
    assert out == {"verdict": "changes_requested", "feedback": "- fix X"}
    # the last tag wins (the prompt itself may be quoted earlier)
    assert parse_outcome("review", "<verdict>approved</verdict> ... <verdict>changes_requested</verdict>")["verdict"] \
        == "changes_requested"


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
    assert "--disallowedTools" in rev and "Edit" not in rev[rev.index("--allowedTools"):]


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


def test_prior_feedback_reaches_implementer_and_reviewer(tmp_path, cfg):
    from conductor.kitty import Kitty
    from conductor.runner import Runner
    from conductor.scheduler import Scheduler
    cfg.data_dir = tmp_path / "data"
    proj = cfg.projects[0].path
    d = proj / "kitty-specs" / "m" / "tasks" / "WP03-gen"
    d.mkdir(parents=True)
    (d / "review-cycle-1.md").write_text("old")
    (d / "review-cycle-2.md").write_text("# cycle 2\n**Verdict: changes requested** fix the catch body")
    st = State(tmp_path / "db")
    sch = Scheduler(cfg, tmp_path / "c.yaml", st, Kitty(), Runner(st, cfg.data_dir))
    name = proj.name
    sch.snapshots[(name, "m")] = snap(WPInfo("WP03", "planned", [], cycles=2, ready=True))
    sch.snapshots[(name, "m")].project = name
    cycle, path, text = sch.prior_feedback(name, "m", "WP03")
    assert cycle == 2 and "catch body" in text
    assert "catch body" in sch._feedback_section(name, "m", "WP03")
    assert "catch body" in sch._prior_review_section(name, "m", "WP03", WPInfo("WP03", "for_review", [], cycles=2))
    # a WP that was never rejected gets no feedback section
    assert sch._prior_review_section(name, "m", "WP03", WPInfo("WP03", "for_review", [])) == ""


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
    ad = ClaudeAdapter(AgentCfg(binary="claude"), Permissions(allowed_tools=["Read"], review_allowed_tools=["Read"]))
    sb = Sandbox(read_only=[Path("/repo/kitty-specs/m")], scratch=tmp_path / "scratch" / "7")
    for role in ("implement", "review"):
        launch = ad.start(role, "p", Path("/w"), "sid", sb)
        argv = launch.argv
        assert ["--add-dir", "/repo/kitty-specs/m"] == argv[argv.index("--add-dir"):argv.index("--add-dir") + 2]
        assert str(sb.scratch) in argv
        deny = argv[argv.index("--disallowedTools") + 1:argv.index("--allowedTools")]
        assert "Edit(//repo/kitty-specs/m/**)" in deny and "Write(//repo/kitty-specs/m/**)" in deny
        assert ("Edit" in deny) == (role == "review")
        assert launch.env["TMPDIR"] == str(sb.scratch) and sb.scratch.is_dir()
