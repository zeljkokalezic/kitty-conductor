"""One project that runs both frameworks: .kittify/ and openspec/ side by side. Its missions come from both, each
runs on its own framework, and a new mission picks one."""
import asyncio
import subprocess

import pytest
import yaml

NO_CLI = "/nonexistent/openspec"


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


def add_change(repo, name, title):
    d = repo / "openspec" / "changes" / name
    d.mkdir(parents=True)
    (d / ".openspec.yaml").write_text("schema: spec-driven\n")
    (d / "proposal.md").write_text(f"# {title}\n")
    (d / "tasks.md").write_text("## 1. Core\n- [ ] 1.1 Do it\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", f"propose {name}")


def add_mission(repo, slug):
    d = repo / "kitty-specs" / slug
    d.mkdir(parents=True)
    return {"mission_slug": slug, "friendly_name": f"Mission {slug}", "feature_dir": str(d)}


@pytest.fixture
def mixed(tmp_path):
    """A conductor with one project, `shop`, that has both .kittify/ and openspec/: one OpenSpec change
    (add-mul) and one spec-kitty mission (001-login, served by a fake `kitty.missions`)."""
    from conductor.web.app import create_app
    repo = tmp_path / "shop"
    (repo / ".kittify").mkdir(parents=True)
    (repo / "openspec").mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    add_change(repo, "add-mul", "Add multiplication")
    cfg_path = tmp_path / "conductor.yaml"
    cfg_path.write_text(yaml.safe_dump({
        "projects": [{"path": str(repo)}],
        "agents": {"strata": {"binary": "claude-strata"}, "claude": {"binary": "claude"}},
        "routing": {"implement": "strata", "review": "claude"},
        "data_dir": str(tmp_path / "data"),
        "openspec": NO_CLI,
        "spec_kitty": "/nonexistent/spec-kitty",
    }))
    app = create_app(cfg_path)
    sched = app.state.sched
    sk_missions = [add_mission(repo, "001-login")]
    sched.kitty.missions = lambda path: list(sk_missions)
    sched.kitty.meta = lambda path, slug: {"created_at": "2026-12-15T10:00:00"}
    return app, sched, repo, sk_missions


def test_missions_of_both_frameworks_are_listed_and_each_runs_on_its_own(mixed):
    _app, sched, repo, _sk = mixed
    p = repo.name
    assert sched.framework_names(p) == ["spec-kitty", "openspec"]
    assert sched.cfg.frameworks_in_use() == {"spec-kitty", "openspec"}
    asyncio.run(sched.refresh_missions(force=True))
    assert [(m["mission_slug"], m["framework"]) for m in sched.missions[p]] == [
        ("001-login", "spec-kitty"), ("add-mul", "openspec")]
    assert sched.fw(p, "add-mul").name == "openspec" and sched.fw(p, "001-login").name == "spec-kitty"
    assert sched.spec(p, "add-mul").initial_phase == "propose" and sched.spec(p, "001-login").initial_phase == "specify"
    assert sched.is_phase(p, "propose", "add-mul") and not sched.is_phase(p, "propose", "001-login")
    assert sched.is_phase(p, "propose") and sched.is_phase(p, "specify")  # no mission: any framework's phase
    # The sandbox of a WP run follows its mission's framework too.
    assert sched.sandbox(p, "add-mul", 1, "review", "WP01").writable  # OpenSpec reviewers write feedback
    assert not sched.sandbox(p, "001-login", 2, "review", "WP01").writable


def test_framework_is_found_from_the_mission_directory_before_any_list(mixed):
    _app, sched, repo, _sk = mixed
    p = repo.name
    sched._mission_fw.clear()
    assert sched.fw(p, "add-mul").name == "openspec"
    assert sched.fw(p, "001-login").name == "spec-kitty"
    assert sched.fw(p, "unknown").name == "spec-kitty"  # nothing says: the primary


def test_one_framework_failing_to_list_keeps_the_other_visible(mixed):
    _app, sched, repo, _sk = mixed
    p = repo.name

    def broken(path):
        raise RuntimeError("spec-kitty not installed")
    sched.kitty.missions = broken
    asyncio.run(sched.refresh_missions(force=True))
    assert [m["mission_slug"] for m in sched.missions[p]] == ["add-mul"]


def test_a_name_both_frameworks_use_keeps_the_primary_one(mixed):
    _app, sched, repo, _sk = mixed
    p = repo.name
    add_change(repo, "001-login", "Same name")
    asyncio.run(sched.refresh_missions(force=True))
    asyncio.run(sched.refresh_missions(force=True))
    assert [(m["mission_slug"], m["framework"]) for m in sched.missions[p]] == [
        ("001-login", "spec-kitty"), ("add-mul", "openspec")]
    warnings = [e for e in sched.state.events(20) if "has a mission named 001-login too" in e["message"]]
    assert len(warnings) == 1  # logged once


def test_new_mission_takes_the_chosen_framework_and_adopts_only_its_own(mixed):
    _app, sched, repo, sk = mixed
    p = repo.name
    calls = []

    async def fake_dispatch(project, mission, phase, brief=""):
        calls.append((mission, phase))
    sched.dispatch_phase = fake_dispatch
    did = asyncio.run(sched.start_mission(p, "Add division to the calculator", framework="openspec"))
    d = sched.state.draft(did)
    assert d["framework"] == "openspec"
    assert calls == [(f"draft-{did}", "propose")]
    assert sched.fw(p, f"draft-{did}").name == "openspec"
    # A spec-kitty mission someone creates meanwhile is not this OpenSpec draft's.
    sk.append(add_mission(repo, "002-search"))
    asyncio.run(sched.refresh_missions(force=True))
    asyncio.run(sched.draft_step(sched.state.drafts(project=p)[0]))
    assert sched.state.drafts(project=p)[0]["mission"] is None
    # The change the propose agent created is.
    add_change(repo, "add-div", "Add division")
    asyncio.run(sched.refresh_missions(force=True))
    asyncio.run(sched.draft_step(sched.state.drafts(project=p)[0]))
    assert sched.state.drafts(project=p)[0]["mission"] == "add-div"
    # No choice: the project's primary framework (spec-kitty's specify).
    calls.clear()
    asyncio.run(sched.start_mission(p, "Add a search page"))
    assert calls[0][1] == "specify"
    with pytest.raises(ValueError, match="doesn't run bmad"):
        asyncio.run(sched.start_mission(p, "Something else", framework="bmad"))


def test_old_drafts_without_a_framework_use_the_primary(tmp_path):
    from conductor.state import State
    st = State(tmp_path / "db")
    did = st.add_draft("shop", "brief", "claude", [])
    assert st.draft(did)["framework"] is None
    assert st.draft(did + 1) is None


def test_dashboard_shows_both_flows_and_starts_either(mixed):
    from fastapi.testclient import TestClient
    app, sched, repo, _sk = mixed
    p = repo.name
    client = TestClient(app)
    started = []

    async def fake_dispatch(project, mission, phase, brief=""):
        started.append(phase)
    sched.dispatch_phase = fake_dispatch
    asyncio.run(sched.refresh_missions(force=True))
    home = client.get("/").text
    assert 'name="framework"' in home and "(spec-kitty + OpenSpec)" in home
    ov = client.get("/p/overview").text
    assert "Add multiplication" in ov and "Mission 001-login" in ov
    assert '<span class="badge">OpenSpec</span>' in ov and '<span class="badge">spec-kitty</span>' in ov
    for url in (f"/m/{p}/add-mul", f"/p/pipeline/{p}/add-mul", f"/m/{p}/add-mul/phase/propose",
                f"/p/board/{p}/add-mul", f"/m/{p}/001-login/phase/specify"):
        r = client.get(url)
        assert r.status_code == 200, (url, r.text[-2000:])
    assert client.get(f"/m/{p}/add-mul/phase/specify").status_code == 404  # not an OpenSpec phase
    r = client.post("/api/missions/new", data={"project": p, "brief": "Add division please", "framework": "openspec"})
    assert r.json()["ok"] and r.json()["url"].endswith("/phase/propose"), r.text
    r = client.post("/api/missions/new", data={"project": p, "brief": "Add a login page", "framework": "spec-kitty"})
    assert r.json()["ok"] and r.json()["url"].endswith("/phase/specify"), r.text
    assert started == ["propose", "specify"]
    r = client.post("/api/missions/new", data={"project": p, "brief": "Add a login page", "framework": "bmad"})
    assert not r.json()["ok"] and "doesn't run bmad" in r.json()["error"]
    ov = client.get("/p/overview").text
    assert "Proposing" in ov and "Specifying" in ov and "/phase/propose" in ov
    # gate names are checked against the mission's own pipeline
    r = client.post("/api/approve", data={"project": p, "mission": "add-mul", "gate": "after:specify"})
    assert not r.json().get("ok")
    r = client.post("/api/approve", data={"project": p, "mission": "add-mul", "gate": "after:propose"})
    assert r.json().get("ok"), r.text


def test_a_draft_for_a_framework_the_project_no_longer_runs_is_left_alone(mixed):
    _app, sched, repo, _sk = mixed
    p = repo.name
    calls = []

    async def fake_dispatch(project, mission, phase, brief=""):
        calls.append(phase)
    sched.dispatch_phase = fake_dispatch
    did = sched.state.add_draft(p, "Add division", "claude", [], framework="openspec")
    sched.frameworks[p] = [sched._sk]  # the project was pinned to spec-kitty since
    asyncio.run(sched.draft_step(sched.state.draft(did) | {"key": f"draft-{did}", "known": [], "brief": "x"}))
    asyncio.run(sched.draft_step(sched.state.draft(did) | {"key": f"draft-{did}", "known": [], "brief": "x"}))
    assert calls == []  # never re-run as a spec-kitty specify
    assert len([e for e in sched.state.events(20) if "no longer runs" in e["message"]]) == 1
