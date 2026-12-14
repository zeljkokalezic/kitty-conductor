"""Escalation after review rejections: after `escalation.after` rejections a stronger agent takes a work package
over from the routed implementer, instead of the implementer reworking it until `max_review_cycles` blocks it.
Failed checks of the test gate never count; the escalated WP is reviewed by someone other than its implementer;
and an escalation agent out of quota blocks the WP (or waits, if configured)."""
import asyncio
import json
import time
from pathlib import Path

import pytest
import yaml

from conductor.config import AgentCfg, Config, Escalation, Limits, ProjectCfg, Routing
from conductor.health import Health
from conductor.scheduler import Snapshot, WPInfo, decide, escalation_note
from conductor.state import CHECK, Run
from test_openspec import NO_CLI, git, make_change, tick


def make_cfg(tmp_path, esc=None, project_esc=None, max_cycles=3, review="claude", fallbacks=None, check=None):
    (tmp_path / ".kittify").mkdir(exist_ok=True)
    fallbacks = fallbacks or {}
    agents = {name: AgentCfg(binary=binary, max_parallel=2, fallback=fallbacks.get(name))
              for name, binary in (("strata", "claude-strata"), ("claude", "claude"), ("agy", "agy"))}
    if esc is not None:
        agents["strata"].escalation = esc
    return Config(projects=[ProjectCfg(path=tmp_path, escalation=project_esc, check_command=check)],
                  agents=agents, routing=Routing(implement="strata", review=review),
                  limits=Limits(max_review_cycles=max_cycles, max_nudges=1))


def run(id=1, role="implement", status="succeeded", kind="primary", agent="strata", hit_limit=False):
    return Run(id=id, project="p", mission="m", wp="WP01", role=role, kind=kind, parent_id=None, agent=agent,
            status=status, pid=1, session_id=None if role == CHECK else "s", workspace="/w", prompt_file=None,
            log_path=None, cmd=None, exit_code=0 if status == "succeeded" else 1, cost_usd=None, summary=None,
            error="api_error: usage_limit_reached" if hit_limit else None, outcome=None,
            meta=json.dumps({"command": "npm run check"}) if role == CHECK else None,
            started_at=time.time(), ended_at=None)


OK = {"strata": True, "claude": True, "agy": True}
CAP = {"strata": 1, "claude": 2, "agy": 1}


def act(cfg, wps, latest=None, project=None, limited=(), implementers=None, healthy=None, check_limit=None,
        check_failures=None, fallbacks=None):
    snap = Snapshot(project or cfg.projects[0].name, "m", list(wps), {}, 0.0)
    acts = decide(snap, latest or {}, {}, {}, cfg, CAP, healthy or OK, set(), limited=set(limited),
                  fallbacks=fallbacks, implementers=implementers if implementers is not None else {"WP01": "strata"},
                  check_limit=check_limit, check_failures=check_failures)
    return [(a.kind, a.wp, a.agent) for a in acts]


def rejected(cycles, forgiven=0, lane="planned"):
    return [WPInfo("WP01", lane, [], cycles=cycles, forgiven=forgiven, ready=True)]


REVIEWED = {"WP01": run(id=9, role="review", agent="claude")}


# ---- config ----------------------------------------------------------------------------------------------------
def test_without_escalation_nothing_changes(tmp_path):
    cfg = make_cfg(tmp_path)
    assert cfg.escalation_for(tmp_path.name) is None
    assert act(cfg, rejected(2), REVIEWED) == [("rework", "WP01", "strata")]
    assert act(cfg, rejected(3), REVIEWED)[0][0] == "block"


def test_project_escalation_overrides_the_agents_and_false_turns_it_off(tmp_path):
    agent_esc = Escalation(to="claude", reviewer="agy")
    assert make_cfg(tmp_path, esc=agent_esc).escalation_for(tmp_path.name) == agent_esc
    assert make_cfg(tmp_path, esc=agent_esc, project_esc=False).escalation_for(tmp_path.name) is None
    proj = Escalation(to="agy", after=1)
    assert make_cfg(tmp_path, esc=agent_esc, project_esc=proj).escalation_for(tmp_path.name) == proj
    assert make_cfg(tmp_path, project_esc=proj).escalation_for(tmp_path.name) == proj
    # defaults: two rejections, and the WP is blocked when the escalation agent is out of quota
    assert (proj.after, Escalation(to="agy").after, proj.when_limited) == (1, 2, "block")


@pytest.mark.parametrize("esc, max_cycles, message", [
    (Escalation(to="nobody"), 3, "is not a configured agent"),
    (Escalation(to="agy", reviewer="nobody"), 3, "is not a configured agent"),
    (Escalation(to="strata"), 3, "is the implementer itself"),
    (Escalation(to="agy", reviewer="agy"), 3, "must be another agent"),
    (Escalation(to="agy", after=3), 3, "must be below limits.max_review_cycles"),
    (Escalation(to="claude"), 3, "is also the reviewer"),   # claude reviews and has no fallback
])
def test_escalation_config_is_checked(tmp_path, esc, max_cycles, message):
    with pytest.raises(ValueError, match=message):
        make_cfg(tmp_path, esc=esc, max_cycles=max_cycles)
    with pytest.raises(ValueError, match=message):
        make_cfg(tmp_path, project_esc=esc, max_cycles=max_cycles)


def test_escalation_to_the_reviewer_needs_someone_else_to_review(tmp_path):
    esc = Escalation(to="claude", reviewer="agy")
    assert make_cfg(tmp_path, esc=esc).review_alternatives("claude", esc) == ["agy"]
    cfg = make_cfg(tmp_path, esc=Escalation(to="claude"), fallbacks={"claude": "agy"})
    assert cfg.review_alternatives("claude", cfg.escalation_for(tmp_path.name)) == ["agy"]
    # the reviewer's fallback chain never offers the implementer back
    cfg = make_cfg(tmp_path, esc=Escalation(to="claude", reviewer="agy"), fallbacks={"claude": "strata"})
    assert cfg.review_alternatives("claude", cfg.escalation_for(tmp_path.name)) == ["agy", "strata"]


def test_an_idle_agents_escalation_is_only_checked_for_names(tmp_path):
    # agy isn't the routed implementer, so its `after` can't conflict with the limits yet
    cfg = make_cfg(tmp_path)
    raw = cfg.model_dump(mode="json")
    raw["agents"]["agy"]["escalation"] = {"to": "claude", "after": 5}
    Config.model_validate(raw)
    raw["agents"]["agy"]["escalation"] = {"to": "agy"}
    with pytest.raises(ValueError, match="is the implementer itself"):
        Config.model_validate(raw)


def test_yaml_escalation_and_settings_save_keep_it(tmp_path):
    from conductor import config as config_mod
    proj = tmp_path / "proj"
    (proj / ".kittify").mkdir(parents=True)
    (tmp_path / "other" / ".kittify").mkdir(parents=True)
    path = tmp_path / "conductor.yaml"
    path.write_text(yaml.safe_dump({
        "projects": [{"path": str(proj)}, {"path": str(tmp_path / "other"), "framework": "spec-kitty",
                                           "escalation": False}],
        "agents": {"strata": {"binary": "claude-strata", "escalation": {"to": "claude", "reviewer": "agy"}},
                   "claude": {"binary": "claude"}, "agy": {"binary": "agy"}},
        "routing": {"implement": "strata", "review": "claude"}}))
    cfg = config_mod.load(path)
    assert cfg.escalation_for("proj").to == "claude" and cfg.escalation_for("other") is None
    # the dashboard's settings save validates the escalation against the new limits
    with pytest.raises(ValueError, match="must be below limits.max_review_cycles"):
        config_mod.save_routing_and_limits(path, cfg.routing, cfg.limits.model_copy(update={"max_review_cycles": 2}))
    new = config_mod.save_routing_and_limits(path, cfg.routing, cfg.limits.model_copy(update={"max_review_cycles": 4}))
    assert new.agents["strata"].escalation.reviewer == "agy" and new.limits.max_review_cycles == 4


# ---- decide() --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("lane, latest", [("planned", REVIEWED),              # spec-kitty and OpenSpec rejections
                                          ("in_progress", REVIEWED)])         # spec-kitty's older rework flow
def test_rejected_twice_goes_to_the_escalation_agent_until_the_block_limit(tmp_path, lane, latest):
    cfg = make_cfg(tmp_path, esc=Escalation(to="agy"))
    assert act(cfg, rejected(1, lane=lane), latest) == [("rework", "WP01", "strata")]
    snap = Snapshot(tmp_path.name, "m", rejected(2, lane=lane), {}, 0.0)
    [a] = decide(snap, latest, {}, {}, cfg, CAP, OK, set(), implementers={"WP01": "strata"})
    assert (a.kind, a.agent) == ("escalate", "agy")
    assert a.reason == "2 review rejections while strata implemented it"
    # another rejection: agy reworks its own attempt (no second hand-over)...
    agy = {"WP01": run(id=9, role="review", agent="claude")}
    cfg4 = make_cfg(tmp_path, esc=Escalation(to="agy"), max_cycles=4)
    assert act(cfg4, rejected(3, lane=lane), agy, implementers={"WP01": "agy"}) == [("rework", "WP01", "agy")]
    # ...and max_review_cycles still blocks the WP for you
    assert act(cfg, rejected(3, lane=lane), agy, implementers={"WP01": "agy"}) == [("block", "WP01", None)]


def test_an_unblock_forgives_the_rejections_and_the_routed_implementer_tries_again(tmp_path):
    cfg = make_cfg(tmp_path, esc=Escalation(to="agy"))
    assert act(cfg, rejected(4, forgiven=3), REVIEWED, implementers={"WP01": "agy"}) == [("rework", "WP01", "strata")]
    assert act(cfg, rejected(5, forgiven=3), REVIEWED, implementers={"WP01": "strata"})[0][:3] == \
        ("escalate", "WP01", "agy")


def test_failed_checks_never_count_as_rejections(tmp_path):
    cfg = make_cfg(tmp_path, esc=Escalation(to="agy", after=1), check="npm run check")
    failed = run(id=5, role=CHECK, kind=CHECK, status="failed", agent="kitty-conductor")
    wps = [WPInfo("WP01", "for_review", [], cycles=0)]
    # three failed checks in a row and no review yet: still the implementer's to fix, never escalated
    assert act(cfg, wps, {"WP01": failed}, check_limit=3, check_failures={"WP01": 2}) == \
        [("check_fix", "WP01", "strata")]
    assert act(cfg, wps, {"WP01": failed}, check_limit=3, check_failures={"WP01": 3}) == [("block", "WP01", None)]
    # a rejection does count
    assert act(cfg, rejected(1), REVIEWED) == [("escalate", "WP01", "agy")]


def test_escalated_work_is_reviewed_by_someone_else_than_its_implementer(tmp_path):
    cfg = make_cfg(tmp_path, esc=Escalation(to="claude", reviewer="agy"))
    review = [WPInfo("WP01", "for_review", [], cycles=2)]
    impl = {"WP01": run(id=7, agent="claude", kind="escalate")}
    assert act(cfg, review, impl, implementers={"WP01": "claude"}) == [("review", "WP01", "agy")]
    # without a reviewer named, the reviewer's fallback reviews
    cfg = make_cfg(tmp_path, esc=Escalation(to="claude"), fallbacks={"claude": "agy"})
    assert act(cfg, review, impl, implementers={"WP01": "claude"}) == [("review", "WP01", "agy")]
    # the other reviewer is busy or unhealthy: the WP waits rather than claude reviewing its own work
    assert act(cfg, review, impl, implementers={"WP01": "claude"}, healthy={**OK, "agy": False}) == []
    # ...or is out of quota: held, with the reason
    assert act(cfg, review, impl, implementers={"WP01": "claude"}, limited={"agy"}) == [("hold", "WP01", "agy")]
    # the routed implementer's own work still goes to the routed reviewer
    assert act(cfg, review, {"WP01": run(id=7)}) == [("review", "WP01", "claude")]


def test_escalation_agent_out_of_quota_blocks_or_waits_or_uses_its_fallback(tmp_path):
    cfg = make_cfg(tmp_path, esc=Escalation(to="claude", reviewer="agy"))
    [a] = decide(Snapshot(tmp_path.name, "m", rejected(2), {}, 0.0), REVIEWED, {}, {}, cfg, CAP, OK, set(),
                 limited={"claude"}, implementers={"WP01": "strata"})
    assert a.kind == "block" and a.reason == "2 review rejections and claude (escalation) is at its usage limit"
    wait = make_cfg(tmp_path, esc=Escalation(to="claude", reviewer="agy", when_limited="wait"))
    assert act(wait, rejected(2), REVIEWED, limited={"claude"}) == [("hold", "WP01", "claude")]
    # its own fallback takes over (it is someone other than the implementer it replaces)...
    fb = make_cfg(tmp_path, esc=Escalation(to="claude", reviewer="agy"), fallbacks={"claude": "agy"})
    assert act(fb, rejected(2), REVIEWED, limited={"claude"}) == [("escalate", "WP01", "agy")]
    assert act(fb, rejected(2), REVIEWED, limited={"claude"}, fallbacks={"claude": "agy"}) == \
        [("escalate", "WP01", "agy")]
    # ...but a fallback back to the implementer is no escalation: blocked
    back = make_cfg(tmp_path, esc=Escalation(to="claude", reviewer="agy"), fallbacks={"claude": "strata"})
    assert act(back, rejected(2), REVIEWED, limited={"claude"})[0][0] == "block"
    assert act(back, rejected(2), REVIEWED, limited={"claude"}, fallbacks={"claude": "strata"})[0][0] == "block"
    # the routed implementer out of quota before the threshold: its usual fallback rules, unchanged
    assert act(cfg, rejected(1), REVIEWED, limited={"strata"}) == [("hold", "WP01", "strata")]


def test_an_escalated_run_cut_off_by_the_limit_never_falls_back_to_the_implementer(tmp_path):
    cfg = make_cfg(tmp_path, esc=Escalation(to="claude", reviewer="agy"), fallbacks={"claude": "strata"})
    cut = {"WP01": run(id=7, agent="claude", kind="escalate", status="failed", hit_limit=True)}
    wps = [WPInfo("WP01", "in_progress", [], cycles=2)]
    assert act(cfg, wps, cut, limited={"claude"}, implementers={"WP01": "claude"}) == [("hold", "WP01", "claude")]
    # before the threshold the same fallback is fine
    early = {"WP01": run(id=7, agent="claude", status="failed", hit_limit=True)}
    assert act(cfg, [WPInfo("WP01", "in_progress", [], cycles=1)], early, limited={"claude"},
               implementers={"WP01": "claude"}) == [("handoff", "WP01", "strata")]


def test_the_escalation_note_says_why_and_what_to_read():
    note = escalation_note("WP01", "2 review rejections while strata implemented it")
    assert "escalated to you (2 review rejections while strata implemented it)" in note
    assert "every earlier review cycle" in note and "git log" in note and "#" not in note
    with_files = escalation_note("WP01", "x", [Path("/r/WP01-cycle-1.md"), Path("/r/WP01-cycle-2.md")])
    assert with_files.endswith("oldest first:\n- /r/WP01-cycle-1.md\n- /r/WP01-cycle-2.md")


# ---- end to end -------------------------------------------------------------------------------------------------
def test_spec_kitty_wp_is_escalated_with_the_note(tmp_path):
    from conductor.kitty import Kitty
    from conductor.runner import Runner
    from conductor.scheduler import Scheduler
    from conductor.state import State
    cfg = make_cfg(tmp_path, esc=Escalation(to="claude", reviewer="agy"))
    cfg.data_dir = tmp_path / "data"
    st = State(tmp_path / "db")
    sch = Scheduler(cfg, tmp_path / "c.yaml", st, Kitty(), Runner(st, cfg.data_dir))
    sch.health = {a: Health(True, "ok") for a in cfg.agents}
    p = cfg.projects[0].name
    impl = st.add_run(project=p, mission="m", wp="WP01", role="implement", agent="strata", session_id="s1",
                      workspace=str(tmp_path))
    st.update_run(impl, status="succeeded")
    rev = st.add_run(project=p, mission="m", wp="WP01", role="review", agent="claude", workspace=str(tmp_path))
    st.update_run(rev, status="succeeded")
    snap = Snapshot(p, "m", rejected(2), {}, 0.0)

    async def fake_snapshot(project, mission):
        return snap
    sch.snapshot = fake_snapshot
    sent, history = [], []

    async def fake_dispatch(project, mission, wp, role, agent, kind, note=""):
        sent.append((wp, role, agent, kind, note))
        return 42

    async def fake_history(project, mission, wp, agent, note):
        history.append(note)
    sch._dispatch, sch.history = fake_dispatch, fake_history
    asyncio.run(sch.build_step(p, "m"))
    [(wp, role, agent, kind, note)] = sent
    assert (wp, role, agent, kind) == ("WP01", "implement", "claude", "escalate")
    assert "strata implemented it" in note
    assert history == ["Kitty Conductor: 2 review rejections while strata implemented it; escalated WP01 to claude "
                       "(run #42)."]
    assert any("escalated to claude (run #42)" in e["message"] for e in st.events(limit=20))


def test_openspec_wp_is_escalated_then_reviewed_by_another_agent(tmp_path):
    from fastapi.testclient import TestClient

    from conductor.web.app import create_app
    proj = tmp_path / "calc"
    proj.mkdir()
    git(proj, "init", "-q", "-b", "main")
    git(proj, "config", "user.email", "t@example.com")
    git(proj, "config", "user.name", "t")
    (proj / "openspec" / "specs").mkdir(parents=True)
    (proj / "openspec" / "specs" / ".keep").write_text("")
    git(proj, "add", "-A")
    git(proj, "commit", "-qm", "init")
    make_change(proj, tasks="- [ ] 1.1 Add mul\n")
    cfg_path = tmp_path / "conductor.yaml"
    cfg_path.write_text(yaml.safe_dump({
        "projects": [{"path": str(proj)}],
        "agents": {"strata": {"binary": "claude-strata",
                              "escalation": {"to": "claude", "after": 2}},
                   "claude": {"binary": "claude", "fallback": "agy"}, "agy": {"binary": "agy"}},
        "routing": {"implement": "strata", "review": "claude"},
        "limits": {"max_review_cycles": 3},
        "data_dir": str(tmp_path / "data"),
        "openspec": NO_CLI,
    }))
    app = create_app(cfg_path)
    client = TestClient(app)
    sched, st = app.state.sched, app.state.sched.state
    sched.health = {a: Health(True, "ok") for a in ("strata", "claude", "agy")}
    fw, p, m = sched.fw(proj.name), proj.name, "add-mul"
    launched = []
    sched._launch = lambda rid, ln: launched.append((st.run(rid), ln)) or True

    def step():
        sched.invalidate(p, m)
        asyncio.run(sched.build_step(p, m))
        r = st.latest_run(p, m, "WP01")
        st.update_run(r.id, status="succeeded", ended_at=time.time())  # the agent's turn ends
        return st.run(r.id)

    def implement_and_submit(agent, text):
        wt = Path(fw.check_workspace(proj, m, "WP01"))
        (wt / "mul.py").write_text(text)
        tick(wt / "openspec" / "changes" / m / "tasks.md", "1.1")
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", text[:20])
        fw.submit_for_review(proj, m, "WP01", agent)

    def review_and_reject(feedback):
        r = step()
        assert (r.role, r.agent) == ("review", "claude")
        fb = fw.feedback_file(proj, m, "WP01")
        fb.parent.mkdir(parents=True, exist_ok=True)
        fb.write_text(feedback)
        fw.reject(proj, m, "WP01", "claude", fb)

    first = step()
    assert (first.role, first.kind, first.agent) == ("implement", "primary", "strata")
    implement_and_submit("strata", "def mul(a, b):\n    return a + b\n")
    review_and_reject("mul adds")
    second = step()
    assert (second.kind, second.agent) == ("rework", "strata")
    implement_and_submit("strata", "def mul(a, b):\n    return a - b\n")
    review_and_reject("mul subtracts now")

    third = step()  # two rejections: claude takes over, with every earlier review and the note
    assert (third.role, third.kind, third.agent) == ("implement", "escalate", "claude")
    prompt = launched[-1][1].stdin
    assert "escalated to you (2 review rejections while strata implemented it)" in prompt
    assert "mul subtracts now" in prompt  # the rework prompt carries the latest review...
    assert "WP01-cycle-1.md" in prompt and "WP01-cycle-2.md" in prompt  # ...and the note lists every cycle
    assert any("escalated WP01 to claude" in h["note"] for h in st.wp_history(p, m, "WP01"))
    implement_and_submit("claude", "def mul(a, b):\n    return a * b\n")

    review = step()  # claude implemented it, so its fallback reviews it
    assert (review.role, review.agent) == ("review", "agy")
    fw.approve(proj, m, "WP01", "agy", "ok")
    assert fw.wp_lane(proj, m, "WP01") == "approved"
    page = client.get("/settings").text
    assert "takes over from strata" in page and "reviewed by agy" in page
    board = client.get(f"/p/board/{p}/{m}").text
    assert "escalate · claude" in board


def test_without_escalation_a_fallbacks_self_review_never_waits_on_an_unavailable_alternative(tmp_path):
    # strata was out of quota and its fallback claude (the reviewer) implemented the WP
    cfg = make_cfg(tmp_path, fallbacks={"strata": "claude", "claude": "agy"})
    review = [WPInfo("WP01", "for_review", [], cycles=0)]
    impl = {"WP01": run(id=7, agent="claude")}
    assert act(cfg, review, impl, implementers={"WP01": "claude"}) == [("review", "WP01", "agy")]
    assert act(cfg, review, impl, implementers={"WP01": "claude"}, healthy={**OK, "agy": False}) == \
        [("review", "WP01", "claude")]
    assert act(cfg, review, impl, implementers={"WP01": "claude"}, limited={"agy"}, fallbacks={}) == \
        [("review", "WP01", "claude")]


def test_a_limited_escalation_reviewer_hands_to_its_own_fallback(tmp_path):
    cfg = make_cfg(tmp_path, esc=Escalation(to="claude", reviewer="agy"), fallbacks={"agy": "strata"})
    review = [WPInfo("WP01", "for_review", [], cycles=2)]
    impl = {"WP01": run(id=7, agent="claude", kind="escalate")}
    assert act(cfg, review, impl, implementers={"WP01": "claude"}, limited={"agy"}) == [("review", "WP01", "strata")]


def test_escalation_looks_past_an_avoided_fallback_in_the_precomputed_map(tmp_path):
    # claude -> strata -> agy: the scheduler's fallbacks map names strata, which escalation must skip
    cfg = make_cfg(tmp_path, esc=Escalation(to="claude", reviewer="agy"),
                   fallbacks={"claude": "strata", "strata": "agy"})
    assert act(cfg, rejected(2), REVIEWED, limited={"claude"}, fallbacks={"claude": "strata"}) == \
        [("escalate", "WP01", "agy")]


def test_a_chat_cut_off_on_an_escalated_wp_never_falls_back_to_the_implementer(tmp_path):
    cfg = make_cfg(tmp_path, esc=Escalation(to="claude", reviewer="agy"), fallbacks={"claude": "strata"})
    chat = {"WP01": run(id=8, agent="claude", kind="chat", status="failed")}
    chat["WP01"].error = "usage_limit_reached"
    assert act(cfg, [WPInfo("WP01", "in_progress", [], cycles=2)], chat, limited={"claude"},
               implementers={"WP01": "claude"}) == [("hold", "WP01", "claude")]


def test_only_an_escalated_wp_waits_for_another_reviewer(tmp_path):
    # an escalation is configured, but this WP was implemented by strata's fallback claude before any rejection
    cfg = make_cfg(tmp_path, esc=Escalation(to="claude", reviewer="agy"), fallbacks={"strata": "claude"})
    impl = {"WP01": run(id=7, agent="claude")}
    early = [WPInfo("WP01", "for_review", [], cycles=0)]
    assert act(cfg, early, impl, implementers={"WP01": "claude"}, healthy={**OK, "agy": False}) == \
        [("review", "WP01", "claude")]
    escalated = [WPInfo("WP01", "for_review", [], cycles=2)]
    assert act(cfg, escalated, impl, implementers={"WP01": "claude"}, healthy={**OK, "agy": False}) == []


def test_the_escalation_agent_takes_over_from_its_fallback_once_its_quota_is_back(tmp_path):
    cfg = make_cfg(tmp_path, esc=Escalation(to="claude", reviewer="agy"), fallbacks={"claude": "agy"},
                   max_cycles=4)
    snap = Snapshot(tmp_path.name, "m", rejected(3), {}, 0.0)
    [a] = decide(snap, REVIEWED, {}, {}, cfg, CAP, OK, set(), implementers={"WP01": "agy"})
    assert (a.kind, a.agent, a.reason) == ("escalate", "claude", "3 review rejections while agy implemented it")
