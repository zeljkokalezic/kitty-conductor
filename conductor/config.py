"""Load, validate and save conductor.yaml."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

ROLES = ("implement", "review")


class AgentCfg(BaseModel):
    binary: str
    adapter: Literal["claude", "agy", "codex"] | None = None  # inferred from binary name when omitted
    kitty_agent: str | None = None       # value passed to `spec-kitty ... --agent` (claude | antigravity | codex)
    health: str | None = None            # "strata" / "maya" -> probe a local model server before dispatch
    max_parallel: int = 1
    model: str | None = None             # optional --model passed to the agent CLI
    fallback: str | None = None          # another configured agent to use while this agent is at its usage limit
    extra_args: list[str] = Field(default_factory=list)

    @property
    def kind(self) -> str:
        if self.adapter is not None:
            return self.adapter
        name = Path(self.binary).name
        return name if name in ("agy", "codex") else "claude"

    @model_validator(mode="after")
    def _defaults(self) -> "AgentCfg":
        if self.kitty_agent is None:
            self.kitty_agent = {"agy": "antigravity", "codex": "codex"}.get(self.kind, "claude")
        return self


class Routing(BaseModel):
    implement: str
    review: str
    design: str | None = None      # specify, plan, tasks, analyze; OpenSpec's propose (default: the reviewer)
    closeout: str | None = None    # accept, merge, mission review, retrospective; OpenSpec's archive (default: the reviewer)

    def for_phase(self, phase: str) -> str:
        from .frameworks import all_design_phases
        return (self.design if phase in all_design_phases() else self.closeout) or self.review


class Gates(BaseModel):
    """Where autopilot stops for the human, besides questions and Decision Moments (which always stop it).
    Gates name phases of any framework; a gate on a phase a project's framework doesn't have never applies."""
    pause_after: list[str] = Field(default_factory=lambda: ["specify", "plan", "tasks", "propose"])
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
    # spec-kitty | openspec; detected from .kittify/ or openspec/ when omitted (set it when a project has both)
    framework: Literal["spec-kitty", "openspec"] | None = None
    openspec_split_threshold: int = Field(default=6, ge=1)   # fewer tasks than this: one work package
    # Test gate before review: a shell command the conductor runs in the WP's worktree after the implementer
    # hands the WP on and before any reviewer starts (for example `npm run check`). Unset: no gate.
    check_command: str | None = None
    check_timeout_min: int = Field(default=20, ge=1)        # a check still running after this counts as failed
    max_check_failures: int = Field(default=3, ge=1)        # failed checks in a row before the WP is blocked

    @model_validator(mode="after")
    def _blank_check(self) -> "ProjectCfg":
        if self.check_command is not None and not self.check_command.strip():
            self.check_command = None
        return self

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
    openspec: str = "openspec"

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
        from .frameworks import all_phase_ids, detect_framework
        phases = all_phase_ids()
        for g in (*self.gates.pause_after, *self.gates.pause_before):
            if g not in phases:
                raise ValueError(f"gates: unknown phase {g!r} (phases: {', '.join(phases)})")
        for name, acfg in self.agents.items():
            if acfg.fallback is not None:
                if acfg.fallback not in self.agents:
                    raise ValueError(f"agents.{name}.fallback = {acfg.fallback!r} is not a configured agent")
                seen = {name}
                cur: str | None = acfg.fallback
                while cur is not None:
                    if cur in seen:
                        raise ValueError(f"agents.{name}.fallback has a cycle involving {cur!r}")
                    seen.add(cur)
                    cur = self.agents[cur].fallback
        for p in self.projects:
            p.framework = detect_framework(p.path, p.framework)
        return self

    def frameworks_in_use(self) -> set[str]:
        return {p.framework or "spec-kitty" for p in self.projects}

    def resolve_fallback(self, agent: str, limited: set[str], healthy: dict[str, bool],
                         avoid: set[str] = frozenset()) -> str | None:
        """Walk fallback chain from a limited agent to find the first healthy, non-limited, non-avoided agent."""
        seen = {agent}
        cur = self.agents[agent].fallback if agent in self.agents else None
        while cur is not None and cur not in seen:
            seen.add(cur)
            if cur not in limited and healthy.get(cur, False) and cur not in avoid:
                return cur
            cur = self.agents[cur].fallback if cur in self.agents else None
        return None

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


def save_routing_and_limits(path: Path, routing: Routing, limits: Limits, gates: Gates | None = None,
                            fallbacks: dict[str, str | None] | None = None) -> Config:
    """Rewrite routing/limits/gates (and optional per-agent fallbacks) in conductor.yaml, validating first."""
    raw = yaml.safe_load(path.read_text()) or {}
    raw["routing"] = routing.model_dump(exclude_none=True)
    raw["limits"] = limits.model_dump()
    if gates is not None:
        raw["gates"] = gates.model_dump()
    if fallbacks is not None:
        agents = raw.setdefault("agents", {})
        for name, fb in fallbacks.items():
            if name in agents and isinstance(agents[name], dict):
                if fb:
                    agents[name]["fallback"] = fb
                else:
                    agents[name].pop("fallback", None)
    Config.model_validate(raw)  # raises on invalid combination; file untouched
    path.write_text(yaml.safe_dump(raw, sort_keys=False))
    return load(path)
