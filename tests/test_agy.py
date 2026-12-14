import asyncio
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conductor import config as config_mod
from conductor import pipeline as pl
from conductor import usage
from conductor.agents import (
    USAGE_LIMIT,
    AgyAdapter,
    Sandbox,
    StreamRenderer,
    adapter_for,
    parse_result,
    parse_session_id,
    render_event,
    translate_bash_to_agy,
)
from conductor.config import AgentCfg, Config, Gates, Limits, Permissions, ProjectCfg, Routing
from conductor.health import Health
from conductor.kitty import Kitty
from conductor.runner import Runner
from conductor.scheduler import Scheduler, Snapshot, WPInfo, decide
from conductor.state import Run, State
from conductor.web.app import create_app


@pytest.fixture
def fb_cfg(tmp_path):
    (tmp_path / ".kittify").mkdir()
    return Config(
        projects=[ProjectCfg(path=tmp_path)],
        agents={
            "strata": AgentCfg(binary="claude-strata", health="strata"),
            "claude": AgentCfg(binary="claude", max_parallel=2, fallback="antigravity"),
            "antigravity": AgentCfg(binary="agy", adapter="agy", max_parallel=1),
        },
        routing=Routing(implement="strata", review="claude"),
        limits=Limits(max_review_cycles=3, max_nudges=1),
    )


def _run(id=1, role="review", status="succeeded", kind="primary", agent="claude", wp="WP01",
         summary=None, error=None, session_id="s", workspace="/w", meta=None):
    return Run(
        id=id, project="p", mission="m", wp=wp, role=role, kind=kind, parent_id=None, agent=agent,
        status=status, pid=1, session_id=session_id, workspace=workspace, prompt_file=None, log_path=None,
        cmd=None, exit_code=0, cost_usd=None, summary=summary, error=error, outcome=None,
        meta=json.dumps(meta) if meta else None, started_at=time.time(), ended_at=None,
    )


def _snap(*wps):
    return Snapshot("p", "m", list(wps), {}, 0.0)


def test_agent_cfg_infers_agy_and_validates_fallbacks(tmp_path):
    (tmp_path / ".kittify").mkdir()
    agy = AgentCfg(binary="agy")
    assert agy.kind == "agy" and agy.kitty_agent == "antigravity"
    cl = AgentCfg(binary="claude")
    assert cl.kind == "claude" and cl.kitty_agent == "claude"

    with pytest.raises(ValueError, match="not a configured agent"):
        Config(projects=[ProjectCfg(path=tmp_path)],
               agents={"claude": AgentCfg(binary="claude", fallback="missing"),
                       "agy": AgentCfg(binary="agy")},
               routing=Routing(implement="agy", review="claude"))

    with pytest.raises(ValueError, match="cycle"):
        Config(projects=[ProjectCfg(path=tmp_path)],
               agents={
                   "a": AgentCfg(binary="claude", fallback="a"),
                   "b": AgentCfg(binary="agy"),
               },
               routing=Routing(implement="a", review="b"))

    with pytest.raises(ValueError, match="cycle"):
        Config(projects=[ProjectCfg(path=tmp_path)],
               agents={
                   "a": AgentCfg(binary="claude", fallback="b"),
                   "b": AgentCfg(binary="agy", fallback="a"),
               },
               routing=Routing(implement="a", review="b"))


def test_repo_conductor_yaml_loads_with_antigravity_agent(tmp_path):
    # The repo's conductor.yaml is a real setup: its projects point at folders on the author's machine. Check
    # everything else in it (agents, routing, fallbacks, limits) against a stand-in project, so it runs anywhere.
    import yaml
    raw = yaml.safe_load((Path(__file__).parent.parent / "conductor.yaml").read_text())
    (tmp_path / "proj" / ".kittify").mkdir(parents=True)
    raw["projects"] = [{"path": str(tmp_path / "proj")}]
    raw["data_dir"] = str(tmp_path / "data")
    copy = tmp_path / "conductor.yaml"
    copy.write_text(yaml.safe_dump(raw))
    cfg = config_mod.load(copy)
    assert "antigravity" in cfg.agents
    assert cfg.agents["antigravity"].kind == "agy"
    # Fallback targets are user-editable via /settings; only check validity.
    for acfg in cfg.agents.values():
        assert acfg.fallback is None or acfg.fallback in cfg.agents


def test_save_routing_and_limits_roundtrips_fallbacks(tmp_path):
    (tmp_path / ".kittify").mkdir()
    p = tmp_path / "conductor.yaml"
    p.write_text(
        f"projects:\n  - path: {tmp_path}\n"
        "agents:\n"
        "  strata:\n    binary: claude-strata\n"
        "  claude:\n    binary: claude\n"
        "  antigravity:\n    binary: agy\n"
        "routing:\n  implement: strata\n  review: claude\n"
    )
    saved = config_mod.save_routing_and_limits(
        p, Routing(implement="strata", review="claude"), Limits(), fallbacks={"claude": "antigravity", "strata": None}
    )
    assert saved.agents["claude"].fallback == "antigravity"
    assert saved.agents["strata"].fallback is None
    saved2 = config_mod.save_routing_and_limits(
        p, Routing(implement="strata", review="claude"), Limits(), fallbacks={"claude": None}
    )
    assert saved2.agents["claude"].fallback is None


def test_translate_bash_to_agy():
    assert translate_bash_to_agy("Read") is None
    assert translate_bash_to_agy("Bash(pwd)") == "command(pwd)"
    assert translate_bash_to_agy("Bash(git *)") == "command(git)"
    assert translate_bash_to_agy("Bash(git log *)") == "command(git log)"
    assert translate_bash_to_agy("Bash(sed -n *)") == "command(sed -n)"
    assert translate_bash_to_agy("Bash(spec-kitty agent tasks move-task * --to for_review*)") == (
        "command(regex:spec\\-kitty agent tasks move\\-task .* \\-\\-to for_review.*)"
    )


def test_agy_adapter_argv_settings_sandbox_and_workflow_expansion(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    wf_dir = tmp_path / ".agent" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "spec-kitty.plan.md").write_text("---\ndescription: plan\n---\nRun plan with $ARGUMENTS now.\n")

    perms = Permissions(
        allowed_tools=["Read", "Edit", "Bash(git *)", "Bash(npm *)"],
        review_allowed_tools=["Read", "Bash(git diff *)", "Bash(spec-kitty agent tasks move-task * --to approved*)"],
        design_allowed_tools=["Read", "Edit", "Bash(spec-kitty *)"],
    )
    ad = adapter_for(AgentCfg(binary="agy", model="gemini-4-hydrogen-high"), perms)
    assert isinstance(ad, AgyAdapter)

    sb = Sandbox(read_only=[tmp_path / "repo" / "kitty-specs" / "m"], scratch=tmp_path / "scratch" / "1")
    worktree = tmp_path / "repo" / ".worktrees" / "m-lane-a"

    impl = ad.start("implement", "Implement WP01", worktree, None, sb)
    assert not any("dangerously" in a for a in impl.argv)
    assert "--input-format" in impl.argv and "--output-format" in impl.argv
    assert "--disable-slash-commands" in impl.argv
    assert "--model" in impl.argv and "gemini-4-hydrogen-high" in impl.argv
    impl_settings = json.loads((sb.scratch / "agy-settings.json").read_text())
    assert impl_settings["agentMode"] == "accept-edits"
    assert "command(git)" in impl_settings["permissions"]["allow"]
    assert f"write_file({sb.scratch})" in impl_settings["permissions"]["allow"]
    assert f"write_file({sb.read_only[0]})" in impl_settings["permissions"]["deny"]
    assert "command(git push)" in impl_settings["permissions"]["deny"]
    assert json.loads(impl.stdin)["event"] == "user"
    assert "Implement WP01" in impl.display_prompt

    sb_rev = Sandbox(read_only=[tmp_path / "repo" / "kitty-specs" / "m"], scratch=tmp_path / "scratch" / "2")
    rev = ad.start("review", "Review WP01", worktree, None, sb_rev)
    rev_settings = json.loads((sb_rev.scratch / "agy-settings.json").read_text())
    assert rev_settings["agentMode"] == ""
    assert f"write_file({worktree})" in rev_settings["permissions"]["ask"]
    assert f"write_file({sb_rev.read_only[0] / 'tasks'})" in rev_settings["permissions"]["allow"]
    assert f"write_file({sb_rev.scratch})" in rev_settings["permissions"]["allow"]
    assert "command(git -C " + str(worktree) + " diff)" in rev_settings["permissions"]["allow"]

    sb_phase = Sandbox(read_only=[], scratch=tmp_path / "scratch" / "3")
    phase = ad.start("plan", "/spec-kitty.plan --mission m1", tmp_path / "repo", None, sb_phase)
    assert "Run plan with --mission m1 now." in phase.display_prompt

    resumed = ad.resume("review", "Continue please", worktree, "conv-123", sb_rev)
    assert "--conversation" in resumed.argv and "conv-123" in resumed.argv
    assert json.loads(resumed.stdin)["message"]["content"] == "Continue please"


def test_agy_log_parsing_and_stream_renderer(tmp_path):
    log = tmp_path / "run.jsonl"
    lines = [
        json.dumps({"event": "init", "conversation_id": "conv-abc", "init": {"cwd": "/w", "permission_mode": "request-review"}}),
        json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-abc", "step_index": 0, "state": "DONE", "step_type": "user_input"}}),
        json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-abc", "step_index": 1, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "Hello "}}),
        json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-abc", "step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "world\n"}}),
        json.dumps({"event": "step_update", "step_update": {"conversation_id": "conv-abc", "step_index": 2, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "git status"}, "output": "clean"}}}),
        json.dumps({"event": "result", "result": {"conversation_id": "conv-abc", "status": "SUCCESS", "response": "Hello world", "duration_seconds": 1.5, "num_turns": 1, "usage": {"total_tokens": 500}}}),
    ]
    log.write_text("\n".join(lines) + "\n")

    assert parse_session_id(log) == "conv-abc"
    res = parse_result(log)
    assert res["session_id"] == "conv-abc"
    assert res["is_error"] is False
    assert res["summary"] == "Hello world"
    assert res["cost_usd"] is None

    renderer = StreamRenderer()
    out = [item for line in lines for item in renderer.feed(line)]
    assert [x["kind"] for x in out] == ["system", "text", "tool", "result", "final"]
    assert out[1]["text"] == "Hello world"
    assert "500 tok" in out[-1]["text"]
    assert render_event(lines[2])["text"] == "Hello "

    quota_log = tmp_path / "quota.jsonl"
    quota_log.write_text(json.dumps({
        "event": "result",
        "result": {"conversation_id": "conv-q", "status": "ERROR", "response": "", "error": "RESOURCE_EXHAUSTED: 429 quota exceeded"},
    }) + "\n")
    qres = parse_result(quota_log)
    assert qres["is_error"] is True and qres["api_error"] == USAGE_LIMIT


def test_runner_saves_display_prompt_and_captures_agy_session_id(tmp_path):
    st = State(tmp_path / "db.sqlite")
    rn = Runner(st, tmp_path / "data")
    rid = st.add_run(project="p", mission="m", wp="WP01", role="review", agent="antigravity")
    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "req = json.loads(sys.stdin.readline())\n"
        "assert req['event'] == 'user'\n"
        "print(json.dumps({'event':'init','conversation_id':'agy-conv-42','init':{'cwd':'.','permission_mode':'request-review'}}))\n"
        "print(json.dumps({'event':'result','result':{'conversation_id':'agy-conv-42','status':'SUCCESS','response':'LGTM','num_turns':1,'usage':{}}}))\n"
    )
    fake_agy.chmod(0o755)

    ad = AgyAdapter(AgentCfg(binary=str(fake_agy), adapter="agy"), Permissions())
    launch = ad.start("review", "Review WP01", tmp_path, None)
    rn.start(rid, launch)
    for _ in range(50):
        if rn.reap(60):
            break
        time.sleep(0.05)
    r = st.run(rid)
    assert r.status == "succeeded" and r.session_id == "agy-conv-42" and r.summary == "LGTM"
    assert (rn.runs_dir / f"{rid}.prompt.md").read_text() == launch.display_prompt
    assert (rn.runs_dir / f"{rid}.stdin").read_text() == launch.stdin


def test_agy_usage_parsing_and_polling(tmp_path, monkeypatch):
    payload = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Models within this group: Gemini 4 Hydrogen",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 0.15,
                                "reset_time": "2099-01-01T00:00:00Z",
                            }
                        ],
                    }
                ]
            },
        },
    }
    u = usage.parse_agy_usage(payload, now=1000.0)
    assert u is not None and not u.limited
    assert len(u.windows) == 1 and u.windows[0].pct == 85 and u.windows[0].level == "warn"

    payload["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = 0.0
    u_lim = usage.parse_agy_usage(payload, now=1000.0)
    assert u_lim is not None and u_lim.limited and u_lim.windows[0].pct == 100

    fake = tmp_path / "agy"
    fake.write_text("#!/bin/sh\necho '" + json.dumps({"status": "ERROR", "error": "unavailable with Gemini API key"}) + "'\n")
    fake.chmod(0o755)
    api_u = usage.poll_agy(str(fake), tmp_path)
    assert api_u.source == "agy api key" and api_u.error is None


def test_decide_fallback_routes_and_hands_off_until_primary_returns(fb_cfg):
    cap = {"strata": 1, "claude": 2, "antigravity": 1}
    ok = {"strata": True, "claude": True, "antigravity": True}

    # Normal: claude reviews
    s_rev = _snap(WPInfo("WP01", "for_review", []))
    assert [(a.kind, a.wp, a.agent) for a in decide(
        s_rev, {"WP01": _run(role="implement", agent="strata")}, {}, {}, fb_cfg, cap, ok, set(), limited=set()
    )] == [("review", "WP01", "claude")]

    # Claude limited -> new review routes to antigravity
    assert [(a.kind, a.wp, a.agent) for a in decide(
        s_rev, {"WP01": _run(role="implement", agent="strata")}, {}, {}, fb_cfg, cap, ok, set(), limited={"claude"}
    )] == [("review", "WP01", "antigravity")]

    # Claude limited -> interrupted in_review run on claude hands off immediately to antigravity
    s_inrev = _snap(WPInfo("WP01", "in_review", []))
    cut_rev = _run(id=5, role="review", agent="claude", status="failed", error=USAGE_LIMIT)
    assert [(a.kind, a.wp, a.agent, a.run_id) for a in decide(
        s_inrev, {"WP01": cut_rev}, {}, {}, fb_cfg, cap, ok, set(), limited={"claude"}
    )] == [("handoff", "WP01", "antigravity", 5)]

    # Cut chat on in_review hands off to antigravity
    cut_chat = _run(id=6, role="review", kind="chat", agent="claude", status="failed", error=USAGE_LIMIT)
    assert [(a.kind, a.wp, a.agent, a.run_id) for a in decide(
        s_inrev, {"WP01": cut_chat}, {}, {}, fb_cfg, cap, ok, set(), limited={"claude"}
    )] == [("handoff", "WP01", "antigravity", 6)]

    # Self-review allowed: if antigravity implemented WP01 and is claude's only fallback, the cut-off
    # review hands off to antigravity (it finishes its own review) instead of holding the mission
    assert [(a.kind, a.wp, a.agent) for a in decide(
        s_inrev, {"WP01": cut_rev}, {}, {}, fb_cfg, cap, ok, set(), limited={"claude"},
        implementers={"WP01": "antigravity"},
    )] == [("handoff", "WP01", "antigravity")]

    # Both claude and antigravity limited -> falls back to hold
    assert [(a.kind, a.wp, a.agent) for a in decide(
        s_inrev, {"WP01": cut_rev}, {}, {}, fb_cfg, cap, ok, set(), limited={"claude", "antigravity"}
    )] == [("hold", "WP01", "claude")]

    # Once claude quota is back -> new review routes back to claude
    assert [(a.kind, a.wp, a.agent) for a in decide(
        s_rev, {"WP01": _run(role="implement", agent="strata")}, {}, {}, fb_cfg, cap, ok, set(), limited=set()
    )] == [("review", "WP01", "claude")]


def test_pipeline_hands_off_limit_cut_phase_when_fallback_ready():
    st = pl.MissionStatus(spec=True)
    cut = _run(id=7, role="plan", wp="plan", agent="claude", status="failed", error=USAGE_LIMIT)
    act = pl.next_phase(st, {"after:specify"}, Gates(), {"plan": cut}, {}, limited={"claude"},
                        fallbacks={"claude": "antigravity"})
    assert (act.kind, act.phase, act.run_id) == ("handoff", "plan", 7)

    hold = pl.next_phase(st, {"after:specify"}, Gates(), {"plan": cut}, {}, limited={"claude"}, fallbacks={})
    assert (hold.kind, hold.phase, hold.run_id) == ("hold", "plan", 7)


def test_scheduler_handoff_and_message_delivery_on_fallback(tmp_path, fb_cfg):
    fb_cfg.data_dir = tmp_path / "data"
    st = State(tmp_path / "db")

    class FakeKitty(Kitty):
        def action(self, project, mission, wp, role, agent, timeout=1800, not_bulk_edit=False):
            return {"stdout": "ok", "workspace_path": str(tmp_path), "prompt_path": str(tmp_path / "p.md"),
                    "prompt": "Review prompt"}

    rn = Runner(st, fb_cfg.data_dir)
    sch = Scheduler(fb_cfg, tmp_path / "c.yaml", st, FakeKitty(), rn)
    sch.health = {"strata": Health(True, "ok"), "claude": Health(False, "usage limit reached"),
                  "antigravity": Health(True, "ready")}
    sch.limited = {"claude"}
    launched = []
    sch._launch = lambda rid, launch: launched.append((rid, launch)) or True

    proj = fb_cfg.projects[0].name
    parent_id = st.add_run(project=proj, mission="m", wp="WP01", role="review", kind="primary",
                           agent="claude", session_id="cl-1", workspace=str(tmp_path), status="failed",
                           error=USAGE_LIMIT)
    new_id = asyncio.run(sch.handoff_wp(proj, "m", "WP01", "antigravity", parent_id))
    assert new_id is not None
    r = st.run(new_id)
    assert r.agent == "antigravity" and r.kind == "handoff" and r.session_id is None
    assert "was cut off by its usage limit" in launched[0][1].display_prompt

    # Queued dashboard message for limited agent hands off to fallback agent
    st.add_message(proj, "m", "plan", "Please proceed with option A")
    p_id = st.add_run(project=proj, mission="m", wp="plan", role="plan", kind="primary",
                      agent="claude", session_id="cl-p", workspace=str(tmp_path), status="succeeded")
    assert p_id > 0
    asyncio.run(sch.deliver_messages())
    latest = st.latest_run(proj, "m", "plan")
    assert latest.agent == "antigravity" and latest.kind == "chat"
    assert "option A" in launched[-1][1].display_prompt


def test_settings_and_health_pill_with_antigravity(tmp_path, monkeypatch):
    # The app's background loop probes every agent (health checks, usage polls) and publishes the results,
    # which would replace the state set below with whatever this machine has installed. Probe fakes instead.
    from conductor import health as health_mod
    agy_usage = usage.Usage([usage.Window("7d", 0.31, 4102444800, "allowed")], "allowed", None, time.time(),
                            source="agy usage")
    monkeypatch.setattr(health_mod, "check", lambda a: Health(True, "ready"))
    monkeypatch.setattr(usage, "poll", lambda binary, cwd, timeout=60, kind="claude", model=None: (
        usage.Usage(agy_usage.windows, "allowed", None, time.time(), source="agy usage") if kind == "agy" else
        usage.Usage([usage.Window("5h", 1.0, 4102444800, "rejected")], "rejected", 4102444800, time.time(),
                    source="usage command")))
    (tmp_path / ".kittify").mkdir()
    cfg_path = tmp_path / "conductor.yaml"
    cfg_path.write_text(
        f"projects:\n  - path: {tmp_path}\n"
        "agents:\n"
        "  strata:\n    binary: claude-strata\n    health: strata\n"
        "  claude:\n    binary: claude\n"
        "  antigravity:\n    binary: agy\n"
        "routing:\n  implement: strata\n  review: claude\n"
        f"data_dir: {tmp_path / 'data'}\n"
    )
    app = create_app(cfg_path)
    with TestClient(app) as client:
        sched = app.state.sched
        sched.usage["antigravity"] = usage.Usage(
            [usage.Window("7d", 0.31, 4102444800, "allowed")], "allowed", None, time.time(), source="agy usage"
        )
        sched.health["antigravity"] = Health(True, "ready")
        sched.health["claude"] = Health(False, "usage limit reached")
        sched.limited = {"claude"}

        r = client.post("/settings", data={
            "implement": "strata",
            "review": "claude",
            "max_review_cycles": "3",
            "run_timeout_min": "60",
            "tick_seconds": "5",
            "max_nudges": "1",
            "fallback_claude": "antigravity",
            "fallback_antigravity": "",
            "fallback_strata": "",
        })
        assert r.status_code == 200
        assert sched.cfg.agents["claude"].fallback == "antigravity"

        hp = client.get("/p/health")
        assert "antigravity" in hp.text and "7d 31%" in hp.text

        ov = client.get("/p/overview")
        assert "fallback → antigravity" in ov.text
