"""The framework layer: detection in config, OpenSpec's pipeline, adapter permissions per framework and the
dashboard with a mixed config (one spec-kitty project, one OpenSpec project)."""
import json
import subprocess
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from conductor import pipeline as pl
from conductor.agents import AgyAdapter, ClaudeAdapter, Sandbox, adapter_for
from conductor.config import AgentCfg, Config, Gates, Permissions, ProjectCfg, Routing
from conductor.frameworks import all_phase_ids, detect_framework
from conductor.frameworks.base import PhaseProgress
from conductor.frameworks.openspec import OPENSPEC_PIPELINE, WP_BIN, OpenSpecFramework
from conductor.frameworks.spec_kitty import SpecKittyFramework

AGENTS = {"strata": AgentCfg(binary="claude-strata"), "claude": AgentCfg(binary="claude")}


def project(tmp_path, name, *markers):
    p = tmp_path / name
    p.mkdir()
    for m in markers:
        (p / m).mkdir()
    return p


def make_cfg(*projects):
    return Config(projects=list(projects), agents=AGENTS, routing=Routing(implement="strata", review="claude"))


# ---- detection ---------------------------------------------------------------------------------------------
def test_framework_is_detected_from_the_marker_directory(tmp_path):
    sk = project(tmp_path, "sk", ".kittify")
    osp = project(tmp_path, "osp", "openspec")
    cfg = make_cfg(ProjectCfg(path=sk), ProjectCfg(path=osp))
    assert [p.framework for p in cfg.projects] == ["spec-kitty", "openspec"]
    assert cfg.frameworks_in_use() == {"spec-kitty", "openspec"}


def test_both_markers_run_both_frameworks_unless_one_is_pinned(tmp_path):
    both = project(tmp_path, "both", ".kittify", "openspec")
    p = make_cfg(ProjectCfg(path=both)).projects[0]
    assert p.frameworks == ["spec-kitty", "openspec"] and p.framework == "spec-kitty"  # primary first
    assert make_cfg(ProjectCfg(path=both, framework="both")).projects[0].frameworks == ["spec-kitty", "openspec"]
    pinned = make_cfg(ProjectCfg(path=both, framework="openspec")).projects[0]
    assert pinned.framework == "openspec" and pinned.frameworks == ["openspec"]
    sk = project(tmp_path, "sk", ".kittify")
    with pytest.raises(ValidationError, match="`framework: both` needs openspec/"):
        make_cfg(ProjectCfg(path=sk, framework="both"))
    assert "frameworks" not in ProjectCfg(path=both).model_dump()  # computed, never written back


def test_neither_marker_or_a_wrong_explicit_framework_is_an_error(tmp_path):
    bare = project(tmp_path, "bare")
    with pytest.raises(ValidationError, match="not a spec-kitty project"):
        make_cfg(ProjectCfg(path=bare))
    sk = project(tmp_path, "sk", ".kittify")
    with pytest.raises(ValidationError, match="not an openspec project"):
        make_cfg(ProjectCfg(path=sk, framework="openspec"))
    with pytest.raises(ValueError, match="unknown framework"):
        detect_framework(sk, "bmad")


def test_gates_accept_phases_of_either_framework(tmp_path):
    sk = project(tmp_path, "sk", ".kittify")
    assert {"propose", "archive", "specify", "retrospective"} <= set(all_phase_ids())
    Config(projects=[ProjectCfg(path=sk)], agents=AGENTS, routing=Routing(implement="strata", review="claude"),
           gates=Gates(pause_after=["propose", "plan"], pause_before=["archive"]))
    with pytest.raises(ValidationError):
        Config(projects=[ProjectCfg(path=sk)], agents=AGENTS, routing=Routing(implement="strata", review="claude"),
               gates=Gates(pause_after=["nonsense"]))


# ---- OpenSpec pipeline -------------------------------------------------------------------------------------
def os_(**done):
    return PhaseProgress(done={"propose": False, "build": False, "merge": False, "archive": False, **done})


def np_os(pr, approvals=(), latest=None, flags=None, gates=None):
    return pl.next_phase(pr, set(approvals), gates or Gates(), latest or {}, flags or {}, spec=OPENSPEC_PIPELINE)


def test_openspec_pipeline_walks_propose_gate_build_gate_merge_archive():
    a = np_os(os_())
    assert (a.kind, a.phase) == ("dispatch", "propose")
    a = np_os(os_(propose=True))
    assert (a.kind, a.phase, a.reason) == ("gate", "build", "after:propose")
    assert pl.gate_label(a.reason, OPENSPEC_PIPELINE) == "Approve the proposal"
    assert np_os(os_(propose=True), approvals={"after:propose"}).kind == "build"
    a = np_os(os_(propose=True, build=True), approvals={"after:propose"})
    assert (a.kind, a.phase, a.reason) == ("gate", "merge", "before:merge")
    a = np_os(os_(propose=True, build=True), approvals={"after:propose", "before:merge"})
    assert (a.kind, a.phase) == ("dispatch", "merge")  # an auto phase: the conductor merges, no agent
    assert OPENSPEC_PIPELINE.phase("merge").auto
    a = np_os(os_(propose=True, build=True, merge=True), approvals={"after:propose", "before:merge"})
    assert (a.kind, a.phase) == ("dispatch", "archive")
    assert np_os(os_(propose=True, build=True, merge=True, archive=True)).kind == "complete"
    # without gates it runs straight through
    free = Gates(pause_after=[], pause_before=[])
    assert np_os(os_(propose=True), gates=free).kind == "build"
    # gates written only for spec-kitty (an older conductor.yaml) leave OpenSpec its own defaults
    old_style = Gates(pause_after=["specify", "plan", "tasks"], pause_before=["accept"])
    assert np_os(os_(propose=True), gates=old_style).reason == "after:propose"
    assert np_os(os_(propose=True, build=True), approvals={"after:propose"}, gates=old_style).reason == "before:merge"


def test_spec_kitty_build_is_never_gated():
    designed = pl.MissionStatus(spec=True, plan=True, tasks=True, analysis=True, wps_total=2)
    gates = Gates(pause_after=["specify", "plan", "tasks", "analyze"], pause_before=["build"])
    assert pl.next_phase(designed, set(), gates, {}, {}).kind == "build"


def test_unconfirmed_proposal_is_flagged_unless_gated():
    pr = os_(propose=True)
    pr.unconfirmed = {"propose"}
    a = np_os(pr, gates=Gates(pause_after=[], pause_before=[]))
    assert (a.kind, a.phase) == ("flag", "propose")
    assert np_os(pr).kind == "gate"


# ---- adapters ----------------------------------------------------------------------------------------------
PERMS = Permissions(allowed_tools=["Read", "Edit", "Bash(spec-kitty agent *)", "Bash(git *)"],
                    review_allowed_tools=["Read", "Bash(spec-kitty agent *)"])


def test_claude_argv_for_openspec_roles(tmp_path):
    osf = OpenSpecFramework("openspec", None, tmp_path)
    ad = ClaudeAdapter(AgentCfg(binary="claude"), PERMS, osf)
    pending = tmp_path / "reviews" / "pending"
    sb = Sandbox(read_only=[tmp_path / "records"], scratch=tmp_path / "s", writable=[pending])
    impl = ad.start("implement", "p", tmp_path, "sid", sb).argv
    rev = ad.start("review", "p", tmp_path, "sid", sb).argv
    prop = ad.start("propose", "p", tmp_path, "sid", sb).argv
    arch = ad.start("archive", "p", tmp_path, "sid", sb).argv
    for argv in (impl, rev, prop, arch):
        allow, deny = argv[argv.index("--allowedTools"):], argv[argv.index("--disallowedTools"):]
        assert not any("spec-kitty" in a for a in allow), allow        # configured spec-kitty rules dropped
        assert "spec-kitty" not in argv[argv.index("--append-system-prompt") + 1]
        assert "Bash(spec-kitty *)" in deny and "Bash(git push*)" in deny
    allow = impl[impl.index("--allowedTools"):]
    assert f"Bash({WP_BIN} *)" in allow and "Bash(openspec archive*)" in impl
    assert f"Bash({WP_BIN} *)" in rev and f"Edit(/{pending}/**)" in rev and str(pending) in rev
    assert "Bash(openspec *)" in prop and "Bash(openspec archive*)" in prop  # denied before propose finishes
    assert "Bash(openspec archive*)" not in arch[arch.index("--disallowedTools"):arch.index("--allowedTools")]
    assert "kitty-conductor wp" in impl[impl.index("--append-system-prompt") + 1]


def test_spec_kitty_argv_is_unchanged_by_default(tmp_path):
    plain = ClaudeAdapter(AgentCfg(binary="claude"), PERMS).start("implement", "p", tmp_path, "sid").argv
    sk = ClaudeAdapter(AgentCfg(binary="claude"), PERMS, SpecKittyFramework()).start(
        "implement", "p", tmp_path, "sid").argv
    assert plain == sk and "Bash(spec-kitty agent *)" in plain and not any(WP_BIN in a for a in plain)


def test_agy_settings_for_openspec_and_skill_expansion(tmp_path):
    osf = OpenSpecFramework("openspec", None, tmp_path)
    ad = adapter_for(AgentCfg(binary="agy", adapter="agy"), PERMS, osf)
    assert isinstance(ad, AgyAdapter)
    pending = tmp_path / "pending"
    sb = Sandbox(read_only=[], scratch=tmp_path / "s", writable=[pending])
    ad.start("review", "p", tmp_path, None, sb)
    rev = json.loads((sb.scratch / "agy-settings.json").read_text())
    assert f"write_file({pending})" in rev["permissions"]["allow"]
    assert not any("spec-kitty" in r for r in rev["permissions"]["allow"])
    skill = tmp_path / ".claude" / "skills" / "openspec-propose"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: openspec-propose\nallowed-tools: Bash(openspec:*)\n---\n"
                                    "Create a change with `openspec new change`.\n")
    launch = ad.start("propose", "/openspec-propose Add division", tmp_path, None, sb)
    content = json.loads(launch.stdin)["message"]["content"]
    assert "openspec new change" in content and "Add division" in content
    assert "/openspec-propose" not in content and "allowed-tools" not in content


# ---- dashboard with a mixed config -------------------------------------------------------------------------
def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


def test_dashboard_with_a_spec_kitty_and_an_openspec_project(tmp_path):
    from fastapi.testclient import TestClient
    from conductor.web.app import create_app
    sk = project(tmp_path, "sk", ".kittify")
    osp = project(tmp_path, "calc", "openspec")
    git(osp, "init", "-q", "-b", "main")
    git(osp, "config", "user.email", "t@example.com")
    git(osp, "config", "user.name", "t")
    d = osp / "openspec" / "changes" / "add-mul"
    d.mkdir(parents=True)
    (d / ".openspec.yaml").write_text("schema: spec-driven\n")
    (d / "proposal.md").write_text("# Add multiplication\n")
    (d / "tasks.md").write_text("## 1. Core\n- [ ] 1.1 Add mul\n")
    git(osp, "add", "-A")
    git(osp, "commit", "-qm", "propose")
    cfg_path = tmp_path / "conductor.yaml"
    cfg_path.write_text(yaml.safe_dump({
        "projects": [{"path": str(sk)}, {"path": str(osp)}],
        "agents": {"strata": {"binary": "claude-strata"}, "claude": {"binary": "claude"}},
        "routing": {"implement": "strata", "review": "claude"},
        "data_dir": str(tmp_path / "data"),
        "openspec": "/nonexistent/openspec",
        "spec_kitty": "/nonexistent/spec-kitty",
    }))
    app = create_app(cfg_path)
    client = TestClient(app)
    import asyncio
    asyncio.run(app.state.sched.refresh_missions(force=True))
    for url in ("/", "/p/overview", "/m/calc/add-mul", "/p/pipeline/calc/add-mul", "/m/calc/add-mul/phase/propose",
                "/p/phase/calc/add-mul/propose/info", "/m/calc/add-mul/phase/merge", "/m/calc/add-mul/wp/WP01",
                "/p/board/calc/add-mul", "/p/health"):
        r = client.get(url)
        assert r.status_code == 200, (url, r.text[-2000:])
        assert "spec-kitty merge" not in r.text and "kitty-specs" not in r.text, url
    assert "Add multiplication" in client.get("/p/overview").text
    assert "Propose" in client.get("/p/pipeline/calc/add-mul").text
    assert "Add mul" in client.get("/m/calc/add-mul/wp/WP01").text
    # gate names are checked against the project's own pipeline
    r = client.post("/api/approve", data={"project": "calc", "mission": "add-mul", "gate": "after:specify"})
    assert r.status_code in (200, 400) and not r.json().get("ok")
    r = client.post("/api/approve", data={"project": "calc", "mission": "add-mul", "gate": "after:propose"})
    assert r.json().get("ok"), r.text
