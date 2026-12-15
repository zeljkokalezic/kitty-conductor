"""OpenSpec backend: tasks.md split, CLI JSON parsing, the worktree lifecycle and `kitty-conductor wp`.

None of these need the openspec CLI: the JSON fixtures were captured from @fission-ai/openspec 2.4.1, and the
framework falls back to reading the change directory when the CLI is missing."""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from conductor.frameworks.base import FrameworkError
from conductor.frameworks.openspec import (
    OpenSpecFramework,
    parse_apply_json,
    parse_archive_json,
    parse_list_json,
    parse_openspec_tasks,
    parse_status_json,
    parse_validate_json,
)
from conductor.state import State

FIX = Path(__file__).parent / "fixtures" / "openspec"
NO_CLI = "/nonexistent/openspec"


def fixture(name):
    return json.loads((FIX / name).read_text())


# ---- tasks.md → work packages ------------------------------------------------------------------------------
TWO_SECTIONS = """\
## 1. Core
- [ ] 1.1 Add mul
- [x] 1.2 Add tests
- [ ] 1.3 Wire CLI

## 2. Docs
- [ ] 2.1 README
- [ ] 2.2 Changelog
- [ ] 2.3 Examples
"""


def test_small_or_single_section_change_is_one_wp():
    plan = parse_openspec_tasks("## 1. Core\n- [ ] 1.1 a\n- [ ] 1.2 b\n\n## 2. Docs\n- [ ] 2.1 c\n")
    assert plan.mode == "single" and [w.wp_id for w in plan.wps] == ["WP01"] and len(plan.wps[0].tasks) == 3
    one = "## 1. Core\n" + "".join(f"- [ ] 1.{i} t{i}\n" for i in range(1, 9))
    plan = parse_openspec_tasks(one)
    assert plan.mode == "single" and len(plan.wps[0].tasks) == 8
    assert plan.wps[0].title == "All tasks"


def test_six_tasks_across_sections_split_into_sequential_wps():
    plan = parse_openspec_tasks(TWO_SECTIONS)
    assert plan.mode == "sections"
    assert [(w.wp_id, w.title, w.deps, len(w.tasks)) for w in plan.wps] == [
        ("WP01", "Core", [], 3), ("WP02", "Docs", ["WP01"], 3)]
    assert [t.id for t in plan.wps[0].tasks] == ["1.1", "1.2", "1.3"]
    assert parse_openspec_tasks(TWO_SECTIONS, threshold=7).mode == "single"


def test_locked_split_survives_edits_mid_build():
    lock = parse_openspec_tasks(TWO_SECTIONS).lock()
    # tasks dropped below the threshold and a third section appeared: the split stays, new work joins the last WP
    edited = "## 1. Core\n- [x] 1.1 a\n\n## 2. Docs\n- [ ] 2.1 b\n\n## 3. Extra\n- [ ] 3.1 c\n"
    plan = parse_openspec_tasks(edited, locked=lock)
    assert [w.wp_id for w in plan.wps] == ["WP01", "WP02"]
    assert [t.id for t in plan.wps[1].tasks] == ["2.1", "3.1"]
    # a change that started as one WP stays one WP however much it grows
    single = parse_openspec_tasks("- [ ] a\n").lock()
    assert parse_openspec_tasks(TWO_SECTIONS, locked=single).mode == "single"


def test_checkbox_states_follow_openspec():
    text = "- [x] a\n- [X] b\n- [ x] c\n- [ ] d\n- [~] e\n"
    plan = parse_openspec_tasks(text)
    assert [t.done for t in plan.wps[0].tasks] == [True, True, True, False, False]
    assert [t.id for t in plan.wps[0].tasks] == ["1", "2", "3", "4", "5"]  # headingless: sequence numbers


def test_workflow_follow_up_items_are_not_tasks_and_preamble_joins_wp01():
    text = ("- [ ] 0.1 preamble task\n\n" + TWO_SECTIONS +
            "\n## Workflow follow-up\n- [ ] Run openspec archive\n- [ ] Sync specs\n")
    plan = parse_openspec_tasks(text)
    assert plan.mode == "sections"
    assert [t.desc for t in plan.wps[0].tasks][0] == "0.1 preamble task"
    assert not any("archive" in t.desc for w in plan.wps for t in w.tasks)


# ---- CLI JSON ----------------------------------------------------------------------------------------------
def test_list_json_skips_nested_folders():
    assert parse_list_json(fixture("list.json")) == [
        {"name": "add-div", "completed_tasks": 1, "total_tasks": 2, "status": "in-progress"}]


def test_status_json_and_its_error_shape():
    st = parse_status_json(fixture("status.json"))
    assert st["change"] == "add-div" and st["planning_complete"] is True
    assert set(st["artifacts"]) == {"proposal", "design", "specs", "tasks"}
    with pytest.raises(FrameworkError) as e:
        parse_status_json(fixture("status_error.json"))
    assert e.value.code == "change_error" and "not found" in e.value.message


def test_apply_json_and_validate_both_shapes_and_archive():
    ap = parse_apply_json(fixture("apply.json"))
    assert ap["progress"] == {"total": 2, "complete": 1, "remaining": 1}
    assert ap["tasks"][0]["description"] == "1.1 Add div" and ap["tasks"][0]["done"] is True
    assert ap["instruction"]
    assert parse_validate_json(fixture("validate.json")) == (True, [])
    older = {"results": {"changes": [{"id": "x", "valid": False, "issues": [{"message": "no deltas"}]}]}}
    assert parse_validate_json(older) == (False, ["x: no deltas"])
    ar = parse_archive_json(fixture("archive.json"))
    assert ar["archived_as"] == "2026-12-14-add-div" and ar["specs_updated"] is True


# ---- worktree lifecycle in a real git repo -----------------------------------------------------------------
def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


def make_change(proj: Path, slug="add-mul", tasks=TWO_SECTIONS.replace("[x]", "[ ]"), commit=True):
    d = proj / "openspec" / "changes" / slug
    (d / "specs" / "calc").mkdir(parents=True)
    (d / ".openspec.yaml").write_text("schema: spec-driven\n")
    (d / "proposal.md").write_text("# Add multiplication\n\n## Why\nx\n")
    (d / "design.md").write_text("# Design\n")
    (d / "specs" / "calc" / "spec.md").write_text("## ADDED Requirements\n")
    (d / "tasks.md").write_text(tasks)
    if commit:
        git(proj, "add", "-A")
        git(proj, "commit", "-qm", f"propose {slug}")
    return d


@pytest.fixture
def repo(tmp_path):
    proj = tmp_path / "calc"
    proj.mkdir()
    git(proj, "init", "-q", "-b", "main")
    git(proj, "config", "user.email", "t@example.com")
    git(proj, "config", "user.name", "t")
    (proj / "app.py").write_text("print('hi')\n")
    (proj / "openspec" / "specs").mkdir(parents=True)
    (proj / "openspec" / "specs" / ".keep").write_text("")
    git(proj, "add", "-A")
    git(proj, "commit", "-qm", "init")
    return proj


@pytest.fixture
def osf(tmp_path):
    return OpenSpecFramework(NO_CLI, State(tmp_path / "db"), tmp_path / "data")


def tick(tasks_md: Path, *ids):
    t = tasks_md.read_text()
    for i in ids:
        t = t.replace(f"- [ ] {i} ", f"- [x] {i} ")
    tasks_md.write_text(t)


def test_missions_and_progress_without_the_cli(repo, osf):
    make_change(repo)
    (m,) = osf.missions(repo)
    assert (m["mission_slug"], m["friendly_name"], m["archived"]) == ("add-mul", "Add multiplication", False)
    wps, summary = osf.mission_state(repo, "add-mul")
    assert [(w.wp_id, w.lane, w.ready) for w in wps] == [("WP01", "planned", True), ("WP02", "planned", False)]
    pr = osf.phase_progress(repo, "add-mul", [w.lane for w in wps], set())
    assert pr.done == {"propose": True, "build": False, "merge": False, "archive": False}


def test_uncommitted_change_is_refused(repo, osf):
    make_change(repo, commit=False)
    with pytest.raises(FrameworkError) as e:
        osf.prepare_action(repo, "add-mul", "WP01", "implement", "claude")
    assert e.value.code == "CHANGE_NOT_COMMITTED"


def test_worktree_lifecycle_submit_gates_review_and_local_merge(repo, osf):
    make_change(repo)
    r = osf.prepare_action(repo, "add-mul", "WP01", "implement", "claude")
    wt = Path(r.workspace_path)
    assert wt.is_dir() and git(wt, "branch", "--show-current").strip() == "openspec/add-mul"
    assert "spec-kitty" not in r.prompt and "wp submit" in r.prompt and "1.1" in r.prompt and "2.1" not in r.prompt
    assert osf.wp_lane(repo, "add-mul", "WP01") == "in_progress"
    with pytest.raises(FrameworkError) as e:  # nothing ticked yet
        osf.submit_for_review(repo, "add-mul", "WP01", "claude")
    assert e.value.code == "TASKS_OPEN"
    tasks_md = wt / "openspec" / "changes" / "add-mul" / "tasks.md"
    tick(tasks_md, "1.1", "1.2", "1.3")
    (wt / "mul.py").write_text("def mul(a, b):\n    return a * b\n")
    with pytest.raises(FrameworkError) as e:
        osf.submit_for_review(repo, "add-mul", "WP01", "claude")
    assert e.value.code == "DIRTY_WORKTREE"
    git(wt, "add", "-A")
    git(wt, "commit", "-qm", "WP01")
    assert osf.submit_for_review(repo, "add-mul", "WP01", "claude", note="done") == {"lane": "for_review"}

    # the reviewer asks for changes: cycle 1 recorded, the WP goes back to planned
    rv = osf.prepare_action(repo, "add-mul", "WP01", "review", "codex")
    assert "wp approve" in rv.prompt and "git -C" in rv.prompt
    fb = osf.feedback_file(repo, "add-mul", "WP01")
    fb.parent.mkdir(parents=True, exist_ok=True)
    fb.write_text("Add a docstring")
    out = osf.reject(repo, "add-mul", "WP01", "codex", fb)
    assert out["cycle"] == 1 and "Add a docstring" in Path(out["feedback"]).read_text() and not fb.exists()
    assert osf.wp_lane(repo, "add-mul", "WP01") == "planned" and osf.review_cycles(repo, "add-mul") == {"WP01": 1}
    fx = osf.prepare_action(repo, "add-mul", "WP01", "implement", "claude")
    assert fx.fix_mode and "Add a docstring" in fx.prompt
    with pytest.raises(FrameworkError) as e:  # a rework round needs a new commit
        osf.submit_for_review(repo, "add-mul", "WP01", "claude")
    assert e.value.code == "NO_COMMITS"
    (wt / "mul.py").write_text('def mul(a, b):\n    """Multiply."""\n    return a * b\n')
    git(wt, "commit", "-qam", "docstring")
    osf.submit_for_review(repo, "add-mul", "WP01", "claude")
    osf.prepare_action(repo, "add-mul", "WP01", "review", "codex")
    osf.approve(repo, "add-mul", "WP01", "codex", "ok")

    # WP02 becomes ready once WP01 is approved
    wps, _ = osf.mission_state(repo, "add-mul")
    assert [(w.wp_id, w.ready) for w in wps] == [("WP01", False), ("WP02", True)]
    osf.prepare_action(repo, "add-mul", "WP02", "implement", "claude")
    tick(tasks_md, "2.1", "2.2", "2.3")
    (wt / "README.md").write_text("mul\n")
    git(wt, "add", "-A")
    git(wt, "commit", "-qm", "WP02")
    osf.submit_for_review(repo, "add-mul", "WP02", "claude")
    osf.prepare_action(repo, "add-mul", "WP02", "review", "codex")
    osf.approve(repo, "add-mul", "WP02", "codex")

    dry = osf.merge_dry_run(repo, "add-mul")
    assert "Merges cleanly" in dry and "mul.py" in dry and "never pushed" in dry
    main_head = git(repo, "rev-parse", "main").strip()
    osf.merge(repo, "add-mul")
    assert git(repo, "rev-parse", "HEAD^1").strip() == main_head   # --no-ff merge commit on main
    assert (repo / "mul.py").exists() and not wt.exists()
    assert "openspec/add-mul" not in git(repo, "branch", "--list")
    assert not git(repo, "remote")  # nothing to push to, nothing pushed
    wps, _ = osf.mission_state(repo, "add-mul")
    assert {w.lane for w in wps} == {"done"}
    pr = osf.phase_progress(repo, "add-mul", [w.lane for w in wps], set())
    assert pr.done["merge"] and not pr.done["archive"]


def test_merge_refuses_unapproved_wps_and_reports_conflicts(repo, osf):
    make_change(repo, tasks="- [ ] 1.1 one\n")
    r = osf.prepare_action(repo, "add-mul", "WP01", "implement", "claude")
    wt = Path(r.workspace_path)
    with pytest.raises(FrameworkError) as e:
        osf.merge(repo, "add-mul")
    assert e.value.code == "NOT_APPROVED"
    (wt / "app.py").write_text("print('branch')\n")
    tick(wt / "openspec" / "changes" / "add-mul" / "tasks.md", "1.1")
    git(wt, "commit", "-qam", "branch edit")
    (repo / "app.py").write_text("print('main')\n")
    git(repo, "commit", "-qam", "main edit")
    osf.submit_for_review(repo, "add-mul", "WP01", "claude")
    osf.prepare_action(repo, "add-mul", "WP01", "review", "codex")
    osf.approve(repo, "add-mul", "WP01", "codex")
    dry = osf.merge_dry_run(repo, "add-mul")
    assert dry.split("CONFLICTS:\n", 1)[1].splitlines()[0] == "app.py" and "CONFLICT (content)" not in dry
    with pytest.raises(FrameworkError) as e:
        osf.merge(repo, "add-mul")
    assert e.value.code == "MERGE_FAILED"
    assert not git(repo, "status", "--porcelain").strip()  # the failed merge was aborted
    assert Path(r.workspace_path).exists()


def test_archived_change_is_done(repo, osf):
    d = make_change(repo, tasks="- [x] 1.1 one\n")
    arch = repo / "openspec" / "changes" / "archive" / "2026-12-14-add-mul"
    arch.parent.mkdir()
    d.rename(arch)
    (m,) = osf.missions(repo)
    assert m["archived"] and m["mission_slug"] == "add-mul"
    wps, _ = osf.mission_state(repo, "add-mul")
    pr = osf.phase_progress(repo, "add-mul", [w.lane for w in wps], set())
    assert all(pr.done.values())


@pytest.mark.skipif(not shutil.which("openspec"), reason="openspec CLI not installed")
def test_real_cli_lists_and_reports_a_change(repo, tmp_path):
    make_change(repo)
    fw = OpenSpecFramework("openspec", State(tmp_path / "db2"), tmp_path / "data2")
    assert [m["mission_slug"] for m in fw.missions(repo)] == ["add-mul"]


# ---- `kitty-conductor wp` from agent runs -------------------------------------------------------------------
@pytest.fixture
def app_and_repo(tmp_path, repo):
    import yaml
    from conductor.web.app import create_app
    make_change(repo)
    sk = tmp_path / "sk"
    (sk / ".kittify").mkdir(parents=True)
    cfg_path = tmp_path / "conductor.yaml"
    cfg_path.write_text(yaml.safe_dump({
        "projects": [{"path": str(sk)}, {"path": str(repo)}],
        "agents": {"strata": {"binary": "claude-strata"}, "claude": {"binary": "claude"}},
        "routing": {"implement": "strata", "review": "claude"},
        "data_dir": str(tmp_path / "data"),
        "openspec": NO_CLI,
    }))
    return create_app(cfg_path), repo


def test_wp_command_enforces_roles_and_feedback_paths(app_and_repo):
    app, repo = app_and_repo
    sched = app.state.sched
    st = sched.state
    fw = sched.fw(repo.name)
    assert fw.name == "openspec" and sched.fw("sk").name == "spec-kitty"
    fw.prepare_action(repo, "add-mul", "WP01", "implement", "strata")

    def run_for(role):
        rid = st.add_run(project=repo.name, mission="add-mul", wp="WP01", role=role, agent="strata",
                         session_id="s", workspace=str(repo))
        return st.run(rid)

    impl = run_for("implement")
    with pytest.raises(FrameworkError) as e:
        asyncio.run(sched.wp_command(impl, "approve"))
    assert e.value.code == "WRONG_ROLE"
    with pytest.raises(FrameworkError) as e:  # nothing ticked: refused, lane unchanged
        asyncio.run(sched.wp_command(impl, "submit"))
    assert e.value.code == "TASKS_OPEN" and fw.wp_lane(repo, "add-mul", "WP01") == "in_progress"
    wt = fw.worktree(repo, "add-mul")
    tick(wt / "openspec" / "changes" / "add-mul" / "tasks.md", "1.1", "1.2", "1.3")
    git(wt, "commit", "-qam", "WP01")
    assert asyncio.run(sched.wp_command(impl, "submit", note="did it"))["lane"] == "for_review"

    rev = run_for("review")
    fw.prepare_action(repo, "add-mul", "WP01", "review", "claude")
    with pytest.raises(FrameworkError) as e:
        asyncio.run(sched.wp_command(rev, "submit"))
    assert e.value.code == "WRONG_ROLE"
    outside = repo / "feedback.md"
    outside.write_text("nope")
    with pytest.raises(FrameworkError) as e:
        asyncio.run(sched.wp_command(rev, "reject", feedback_file=str(outside)))
    assert e.value.code == "BAD_FEEDBACK_PATH"
    fb = fw.feedback_file(repo, "add-mul", "WP01")
    fb.parent.mkdir(parents=True, exist_ok=True)
    fb.write_text("Missing tests")
    out = asyncio.run(sched.wp_command(rev, "reject", feedback_file=str(fb)))
    assert out["lane"] == "planned" and out["cycle"] == 1
    assert fw.review_cycles(repo, "add-mul")["WP01"] == 1

    # spec-kitty WPs are handed on with spec-kitty's own commands
    sk_run = st.run(st.add_run(project="sk", mission="m", wp="WP01", role="implement", agent="strata",
                               session_id="s", workspace="/w"))
    with pytest.raises(FrameworkError) as e:
        asyncio.run(sched.wp_command(sk_run, "submit"))
    assert e.value.code == "NOT_SUPPORTED"


def test_wp_endpoint_needs_an_active_run(app_and_repo):
    from fastapi.testclient import TestClient
    app, repo = app_and_repo
    client = TestClient(app)
    assert client.post("/api/wp/submit", json={}).status_code == 403
    st = app.state.sched.state
    rid = st.add_run(project=repo.name, mission="add-mul", wp="WP01", role="review", agent="claude",
                     session_id="s", workspace=str(repo))
    r = client.post("/api/wp/submit", json={}, headers={"X-Conductor-Run": str(rid)})
    assert r.status_code == 400 and "WRONG_ROLE" in r.json()["error"]
    st.update_run(rid, status="succeeded")
    assert client.post("/api/wp/approve", json={}, headers={"X-Conductor-Run": str(rid)}).status_code == 403


def test_auto_merge_phase_flags_refusals_then_merges(app_and_repo):
    app, repo = app_and_repo
    sched = app.state.sched
    fw = sched.fw(repo.name)
    sched.dispatching.add((repo.name, "add-mul", "merge"))  # the conductor's own merge holds the checkout
    assert sched._phase_busy(repo.name) and not sched._phase_busy("sk")
    sched.dispatching.discard((repo.name, "add-mul", "merge"))
    assert asyncio.run(sched.run_auto_phase(repo.name, "add-mul", "merge")) is None
    assert "NOT_APPROVED" in sched.state.flags(repo.name, "add-mul")["merge"]["reason"]
    wt = Path(fw.prepare_action(repo, "add-mul", "WP01", "implement", "strata").workspace_path)
    tick(wt / "openspec" / "changes" / "add-mul" / "tasks.md", "1.1", "1.2", "1.3")
    git(wt, "commit", "-qam", "WP01")
    for wp, ids in (("WP01", None), ("WP02", ("2.1", "2.2", "2.3"))):
        if ids:
            fw.prepare_action(repo, "add-mul", wp, "implement", "strata")
            tick(wt / "openspec" / "changes" / "add-mul" / "tasks.md", *ids)
            git(wt, "commit", "-qam", wp)
        fw.submit_for_review(repo, "add-mul", wp, "strata")
        fw.prepare_action(repo, "add-mul", wp, "review", "claude")
        fw.approve(repo, "add-mul", wp, "claude")
    rid = sched.state.add_run(project=repo.name, mission="add-mul", wp="WP02", role="review", agent="claude",
                              session_id="s", workspace=str(wt))
    assert asyncio.run(sched.run_auto_phase(repo.name, "add-mul", "merge")) is None  # an agent still works there
    assert wt.exists()
    sched.state.update_run(rid, status="succeeded")
    text = asyncio.run(sched.run_auto_phase(repo.name, "add-mul", "merge"))
    assert text and "merged" in text and "merge" not in sched.state.flags(repo.name, "add-mul")
    assert fw.phase_progress(repo, "add-mul", ["done", "done"], set()).done["merge"]


def test_repeated_or_emptied_sections_never_hold_the_build():
    dup = "## 1. A\n- [ ] a\n- [ ] b\n- [ ] c\n## 1. B\n- [ ] d\n- [ ] e\n- [ ] f\n"
    plan = parse_openspec_tasks(dup)
    assert plan.mode == "single" and len(plan.wps[0].tasks) == 6
    # a locked split whose first section lost its tasks: WP02 waits on nothing, WP03 on WP02
    plan = parse_openspec_tasks("## 2. B\n- [ ] b\n## 3. C\n- [ ] c\n",
                                locked={"mode": "sections", "sections": [[1], [2], [3]]})
    assert [(w.wp_id, len(w.tasks), w.deps) for w in plan.wps] == [("WP01", 0, []), ("WP02", 1, []),
                                                                    ("WP03", 1, ["WP02"])]


def test_cli_failure_falls_back_to_the_change_dirs(repo, tmp_path):
    make_change(repo)
    bad = tmp_path / "openspec-broken"
    bad.write_text("#!/bin/sh\necho 'boom' >&2\nexit 1\n")
    bad.chmod(0o755)
    fw = OpenSpecFramework(str(bad), State(tmp_path / "db3"), tmp_path / "data3")
    assert [m["mission_slug"] for m in fw.missions(repo)] == ["add-mul"]
    with pytest.raises(FrameworkError) as e:
        fw._cli(repo, "list", "--json")
    assert e.value.code == "CLI_FAILED" and "boom" in e.value.message


def test_unblocked_wp_needs_a_new_commit_and_relative_data_dir_works(repo, tmp_path, monkeypatch):
    make_change(repo, tasks="- [ ] 1.1 one\n")
    monkeypatch.chdir(tmp_path)
    fw = OpenSpecFramework(NO_CLI, State(tmp_path / "db4"), Path("rel-data"))
    wt = Path(fw.prepare_action(repo, "add-mul", "WP01", "implement", "claude").workspace_path)
    assert wt.is_absolute() and (wt / ".git").exists()
    tick(wt / "openspec" / "changes" / "add-mul" / "tasks.md", "1.1")
    git(wt, "commit", "-qam", "one")
    fw.block(repo, "add-mul", "WP01", "claude", "stuck")
    fw.resume_blocked(repo, "add-mul", "WP01", "human")
    with pytest.raises(FrameworkError) as e:
        fw.submit_for_review(repo, "add-mul", "WP01", "claude")
    assert e.value.code == "NO_COMMITS"
    assert fw.wp_detail(repo, "add-mul", "WP01")["frontmatter"]["title"] == "All tasks"


def test_proposal_without_tasks_is_not_ready_to_build(repo, osf):
    make_change(repo, tasks="## 1. Core\nWrite the code.\n\n## Workflow follow-up\n- [ ] archive it\n")
    wps, _ = osf.mission_state(repo, "add-mul")
    assert wps == [] and not osf.phase_progress(repo, "add-mul", [], set()).done["propose"]
    (repo / "openspec" / "changes" / "add-mul" / "tasks.md").write_text("## 1. Core\n- [ ] 1.1 Write the code\n")
    assert osf.phase_progress(repo, "add-mul", [], set()).done["propose"]


def test_wp_endpoint_ignores_a_body_that_is_not_an_object(app_and_repo):
    from fastapi.testclient import TestClient
    app, repo = app_and_repo
    rid = app.state.sched.state.add_run(project=repo.name, mission="add-mul", wp="WP01", role="review",
                                        agent="claude", session_id="s", workspace=str(repo))
    r = TestClient(app).post("/api/wp/approve", json=["x"], headers={"X-Conductor-Run": str(rid)})
    assert r.status_code == 400 and "WRONG_LANE" in r.json()["error"]


# ---- the test gate before review on an OpenSpec change ------------------------------------------------------
def test_check_gate_runs_in_the_change_worktree_and_retry_runs_it_again(tmp_path, repo):
    import time

    import yaml
    from fastapi.testclient import TestClient

    from conductor.web.app import create_app
    make_change(repo, tasks="- [ ] 1.1 Add mul\n")
    cfg_path = tmp_path / "conductor.yaml"
    cfg_path.write_text(yaml.safe_dump({
        "projects": [{"path": str(repo), "check_command": "grep -q 'a \\* b' mul.py || { echo 'mul adds'; exit 1; }",
                      "max_check_failures": 2}],
        "agents": {"strata": {"binary": "claude-strata"}, "claude": {"binary": "claude"}},
        "routing": {"implement": "strata", "review": "claude"},
        "data_dir": str(tmp_path / "data"),
        "openspec": NO_CLI,
    }))
    app = create_app(cfg_path)
    client = TestClient(app)
    sched, st = app.state.sched, app.state.sched.state
    from conductor.health import Health
    sched.health = {"strata": Health(True, "ok"), "claude": Health(True, "ok")}
    fw, p = sched.fw(repo.name), repo.name
    assert fw.check_workspace(repo, "add-mul", "WP01") is None  # no worktree yet
    wt = Path(fw.prepare_action(repo, "add-mul", "WP01", "implement", "strata").workspace_path)
    assert fw.check_workspace(repo, "add-mul", "WP01") == wt
    impl = st.add_run(project=p, mission="add-mul", wp="WP01", role="implement", agent="strata",
                      session_id="sess-1", workspace=str(wt))
    st.update_run(impl, status="succeeded")
    tick(wt / "openspec" / "changes" / "add-mul" / "tasks.md", "1.1")
    (wt / "mul.py").write_text("def mul(a, b):\n    return a + b\n")
    git(wt, "add", "-A")
    git(wt, "commit", "-qm", "WP01")
    fw.submit_for_review(repo, "add-mul", "WP01", "strata")

    real_launch, agents, reviews = sched._launch, [], []
    sched._launch = lambda rid, ln: real_launch(rid, ln) if ln.merge_stderr else (agents.append(ln) or True)

    async def fake_review(project, mission, wp, agent):
        reviews.append((wp, agent))
    sched.review = fake_review

    def step():
        sched.invalidate(p, "add-mul")
        asyncio.run(sched.build_step(p, "add-mul"))

    def finish(rid):
        end = time.time() + 15
        while rid not in sched.runner.reap(60):
            assert time.time() < end, "check did not end"
            time.sleep(0.05)
        asyncio.run(sched._log_ended(st.run(rid)))
        return st.run(rid)

    step()
    first = st.latest_run(p, "add-mul", "WP01")
    assert first.is_check and first.workspace == str(wt)
    assert finish(first.id).status == "failed" and reviews == []
    assert any("check run" in h["note"] for h in st.wp_history(p, "add-mul", "WP01"))
    step()  # back to the implementer, the WP stays for_review
    fix = st.latest_run(p, "add-mul", "WP01")
    assert fix.kind == "check_fix" and "mul adds" in agents[0].stdin
    assert fw.wp_lane(repo, "add-mul", "WP01") == "for_review"

    (wt / "mul.py").write_text("def mul(a, b):\n    return a * b\n")
    git(wt, "commit", "-qam", "fix mul")
    st.update_run(fix.id, status="succeeded", ended_at=time.time())
    step()
    second = st.latest_run(p, "add-mul", "WP01")
    assert second.is_check
    client.post(f"/api/runs/{second.id}/stop")  # you stop it: flagged, not counted as a failure
    assert st.run(second.id).status == "killed"
    step()
    assert "was stopped" in st.flags(p, "add-mul")["WP01"]["reason"] and reviews == []
    r = client.post("/api/retry", data={"project": p, "mission": "add-mul", "wp": "WP01"})
    assert r.status_code == 200 and "WP01" not in st.flags(p, "add-mul")
    third = st.latest_run(p, "add-mul", "WP01")
    assert third.is_check and third.id != second.id
    assert finish(third.id).status == "succeeded"
    step()
    assert reviews == [("WP01", "claude")]
    # the dashboard shows the gate and the check runs
    assert "blocks after 2 failed checks in a row" in client.get("/settings").text
    page = client.get(f"/runs/{third.id}").text
    assert "WP01 check by kitty-conductor" in page and "Command" in page
    # Retry on a check only runs it on a for_review WP (a blocked one is handed back with Unblock)
    fw.block(repo, "add-mul", "WP01", "kitty-conductor", "too many failed checks")
    sched.invalidate(p, "add-mul")
    st.set_flag(p, "add-mul", "WP01", "needs_human", "moved to blocked: the check failed")
    r = client.post("/api/retry", data={"project": p, "mission": "add-mul", "wp": "WP01"})
    assert r.status_code == 400 and "Unblock" in r.json()["error"] and "WP01" in st.flags(p, "add-mul")
    assert st.latest_run(p, "add-mul", "WP01").id == third.id
    board = client.get(f"/p/board/{p}/add-mul").text
    assert f"#{third.id}</a>\n            check · kitty-conductor" in board
    assert client.get(f"/m/{p}/add-mul/wp/WP01").status_code == 200


def test_share_deps_links_node_modules_into_the_worktree(tmp_path):
    project, wt = tmp_path / "proj", tmp_path / "wt"
    (project / "node_modules" / ".bin").mkdir(parents=True)
    (project / "node_modules" / ".package-lock.json").write_text("{}")
    (project / "node_modules" / ".bin" / "vitest").write_text("x")
    (wt / "node_modules" / ".vite").mkdir(parents=True)  # a cache the worktree made on its own
    OpenSpecFramework._share_deps(None, project, wt)
    assert (wt / "node_modules" / ".bin" / "vitest").read_text() == "x"
    assert not (wt / "node_modules").is_symlink() and (wt / "node_modules" / ".vite").is_dir()
    OpenSpecFramework._share_deps(None, project, wt)  # idempotent
    (tmp_path / "bare").mkdir()
    OpenSpecFramework._share_deps(None, tmp_path / "bare", tmp_path / "wt2")  # no deps in the project: no-op
    assert not (tmp_path / "wt2").exists()
