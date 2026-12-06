"""Load, validate and save conductor.yaml."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field, model_validator

ROLES = ("implement", "review")


class AgentCfg(BaseModel):
    binary: str
    kitty_agent: str = "claude"          # value passed to `spec-kitty ... --agent`
    health: str | None = None            # "strata" / "maya" -> probe a local model server before dispatch
    max_parallel: int = 1
    model: str | None = None             # optional --model passed to the agent CLI
    extra_args: list[str] = Field(default_factory=list)


class Routing(BaseModel):
    implement: str
    review: str
    design: str | None = None      # specify, plan, tasks, analyze (default: the reviewer)
    closeout: str | None = None    # accept, merge, mission review, retrospective (default: the reviewer)

    def for_phase(self, phase: str) -> str:
        from .pipeline import DESIGN
        return (self.design if phase in DESIGN else self.closeout) or self.review


class Gates(BaseModel):
    """Where autopilot stops for the human, besides questions and Decision Moments (which always stop it)."""
    pause_after: list[str] = Field(default_factory=lambda: ["specify", "plan", "tasks"])
    pause_before: list[str] = Field(default_factory=lambda: ["merge"])


class Limits(BaseModel):
    max_review_cycles: int = 3
    run_timeout_min: int = 60
    tick_seconds: int = 5
    max_nudges: int = 1
    usage_poll_seconds: int = 60          # how often `claude -p /usage` is checked


class Permissions(BaseModel):
    permission_mode: str = "acceptEdits"
    allowed_tools: list[str] = Field(default_factory=list)         # implementer
    review_allowed_tools: list[str] = Field(default_factory=list)  # reviewer (Edit/Write always denied)
    # Long-running commands an agent may start through `kitty-conductor service start` (glob patterns).
    # The conductor runs them detached and shows them on the dashboard; agents can't keep a process alive.
    service_commands: list[str] = Field(default_factory=lambda: [
        "npm run dev*", "npm run preview*", "npm run bench*", "npx vite*"])
    # Mission phases run in the project root and write kitty-specs/ through spec-kitty's own commands.
    design_allowed_tools: list[str] = Field(default_factory=lambda: [
        "Read", "Edit", "Write", "Glob", "Grep", "TodoWrite", "Skill",
        "Bash(spec-kitty *)", "Bash(git *)", "Bash(npm *)", "Bash(npx *)", "Bash(node *)",
        "Bash(ls *)", "Bash(cat *)", "Bash(head *)", "Bash(tail *)", "Bash(wc *)", "Bash(grep *)", "Bash(rg *)",
    "Bash(find *)", "Bash(sort *)", "Bash(uniq *)", "Bash(cut *)", "Bash(diff *)", "Bash(jq *)", "Bash(echo *)",
    "Bash(printf *)", "Bash(pwd)", "Bash(test *)", "Bash(true)", "Bash(sed *)", "Bash(awk *)", "Bash(mkdir *)",
    "Bash(cd *)"])
    closeout_allowed_tools: list[str] = Field(default_factory=lambda: [
        "Read", "Edit", "Write", "Glob", "Grep", "TodoWrite", "Skill",
        "Bash(spec-kitty *)", "Bash(git *)", "Bash(npm *)", "Bash(npx *)", "Bash(node *)",
        "Bash(ls *)", "Bash(cat *)", "Bash(head *)", "Bash(tail *)", "Bash(wc *)", "Bash(grep *)", "Bash(rg *)",
    "Bash(find *)", "Bash(sort *)", "Bash(uniq *)", "Bash(cut *)", "Bash(diff *)", "Bash(jq *)", "Bash(echo *)",
    "Bash(printf *)", "Bash(pwd)", "Bash(test *)", "Bash(true)", "Bash(sed *)", "Bash(awk *)", "Bash(mkdir *)",
    "Bash(cd *)"])


class Policy(BaseModel):
    """Recorded by spec-kitty on every run-affecting transition (orchestrator-api --policy).
    agent_family is filled in per agent. spec-kitty rejects bypass flags and secret-looking values."""
    orchestrator_id: str = "kitty-conductor"
    orchestrator_version: str = "0.1.0"
    approval_mode: str = "allowlist"
    sandbox_mode: str = "workspace_write"
    network_mode: str = "enabled"

    def for_agent(self, agent: str) -> dict:
        return {**self.model_dump(), "agent_family": agent, "dangerous_flags": []}


class ProjectCfg(BaseModel):
    path: Path

    @property
    def name(self) -> str:
        return self.path.name


class Config(BaseModel):
    projects: list[ProjectCfg]
    agents: dict[str, AgentCfg]
    routing: Routing
    limits: Limits = Field(default_factory=Limits)
    permissions: Permissions = Field(default_factory=Permissions)
    gates: Gates = Field(default_factory=Gates)
    policy: Policy = Field(default_factory=Policy)
    data_dir: Path = Path(".conductor")
    host: str = "127.0.0.1"
    port: int = 9300
    spec_kitty: str = "spec-kitty"

    @model_validator(mode="after")
    def _check(self) -> "Config":
        for role in ROLES:
            name = getattr(self.routing, role)
            if name not in self.agents:
                raise ValueError(f"routing.{role} = {name!r} is not a configured agent")
        for role in ("design", "closeout"):
            name = getattr(self.routing, role)
            if name is not None and name not in self.agents:
                raise ValueError(f"routing.{role} = {name!r} is not a configured agent")
        if self.routing.implement == self.routing.review:
            raise ValueError("routing.implement and routing.review must be different agents")
        from .pipeline import PHASES
        for g in (*self.gates.pause_after, *self.gates.pause_before):
            if g not in PHASES:
                raise ValueError(f"gates: unknown phase {g!r} (phases: {', '.join(PHASES)})")
        for p in self.projects:
            if not (p.path / ".kittify").is_dir():
                raise ValueError(f"{p.path} is not a spec-kitty project (no .kittify/)")
        return self

    def project(self, name: str) -> ProjectCfg:
        for p in self.projects:
            if p.name == name:
                return p
        raise KeyError(name)


def load(path: Path) -> Config:
    raw = yaml.safe_load(path.read_text()) or {}
    cfg = Config.model_validate(raw)
    if not cfg.data_dir.is_absolute():
        cfg.data_dir = (path.parent / cfg.data_dir).resolve()
    return cfg


def save_routing_and_limits(path: Path, routing: Routing, limits: Limits, gates: Gates | None = None) -> Config:
    """Rewrite only routing/limits/gates in conductor.yaml, validating before writing."""
    raw = yaml.safe_load(path.read_text()) or {}
    raw["routing"] = routing.model_dump(exclude_none=True)
    raw["limits"] = limits.model_dump()
    if gates is not None:
        raw["gates"] = gates.model_dump()
    Config.model_validate(raw)  # raises on invalid combination; file untouched
    path.write_text(yaml.safe_dump(raw, sort_keys=False))
    return load(path)
