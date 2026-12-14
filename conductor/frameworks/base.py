"""Shared types for spec framework backends (spec-kitty, OpenSpec, ...).

A backend owns everything that is specific to one spec framework: where a mission's documents live, which
phases a mission goes through and when each is done, how a work package's lane is read and moved, and what
the agents are told. The scheduler's `decide()` and the pipeline's `next_phase()` stay pure and only see
these types.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:  # pragma: no cover
    from ..agents import Sandbox

LANES = ("planned", "claimed", "in_progress", "for_review", "in_review",
         "approved", "done", "blocked", "canceled")
WP_ROLES = ("implement", "review")


class FrameworkError(Exception):
    """A spec framework refused or failed a command. `code` is machine-readable, `message` is for humans."""

    def __init__(self, code: str, message: str, data: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.data = data or {}


@dataclass(frozen=True)
class PhaseSpec:
    id: str
    label: str
    group: Literal["design", "build", "closeout"]
    artifact_label: str
    confirm_marker: bool = False   # the artifact appears before the phase is finished: needs PHASE COMPLETE
    auto: bool = False             # the conductor performs the phase itself (no agent session)


@dataclass(frozen=True)
class PipelineConfig:
    framework: str
    phases: tuple[PhaseSpec, ...]
    default_pause_after: tuple[str, ...]
    default_pause_before: tuple[str, ...]
    initial_phase: str
    # Whether gates apply to the build phase. spec-kitty's never did (its design gates come before analyze), so
    # a `pause_after: [analyze]` can't stop a mission mid-build; OpenSpec's build follows the proposal's gate.
    gate_build: bool = True

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(p.id for p in self.phases)

    @property
    def design(self) -> tuple[str, ...]:
        return tuple(p.id for p in self.phases if p.group == "design")

    @property
    def closeout(self) -> tuple[str, ...]:
        return tuple(p.id for p in self.phases if p.group == "closeout")

    @property
    def phase_roles(self) -> tuple[str, ...]:
        """Phases that run as their own session (everything but the WP loop)."""
        return self.design + self.closeout

    @property
    def labels(self) -> dict[str, str]:
        return {p.id: p.label for p in self.phases}

    @property
    def artifacts(self) -> dict[str, str]:
        return {p.id: p.artifact_label for p in self.phases}

    @property
    def confirmed(self) -> tuple[str, ...]:
        return tuple(p.id for p in self.phases if p.confirm_marker)

    @property
    def auto_phases(self) -> tuple[str, ...]:
        return tuple(p.id for p in self.phases if p.auto)

    def phase(self, phase_id: str) -> PhaseSpec | None:
        return next((p for p in self.phases if p.id == phase_id), None)


@dataclass
class PhaseProgress:
    """Where a mission stands, framework-agnostic. `done[p]` already accounts for staleness."""
    done: dict[str, bool] = field(default_factory=dict)
    stale: dict[str, bool] = field(default_factory=dict)
    unconfirmed: set[str] = field(default_factory=set)
    open_decisions: list[dict] = field(default_factory=list)
    stale_reasons: dict[str, str] = field(default_factory=dict)


@dataclass
class WPState:
    wp_id: str
    lane: str
    deps: list[str] = field(default_factory=list)
    title: str = ""
    cycles: int = 0
    lane_id: str | None = None
    ready: bool = False


@dataclass
class ActionResult:
    """What `prepare_action` hands the scheduler: the workspace to run in and the full prompt."""
    workspace_path: str
    prompt: str
    stdout: str = ""
    prompt_path: str | None = None
    fix_mode: bool = False
    meta: dict = field(default_factory=dict)

    def run_meta(self) -> dict:
        """Recorded on the run (everything but the prompt text)."""
        return {"stdout": self.stdout, "workspace_path": self.workspace_path, "prompt_path": self.prompt_path,
                "fix_mode": self.fix_mode, **self.meta}


@runtime_checkable
class SpecFramework(Protocol):
    """What the scheduler, the agent adapters and the dashboard need from a spec framework backend."""

    name: str

    # ---- identity & health
    def pipeline_spec(self) -> PipelineConfig: ...
    def check_health(self): ...
    def detect(self, project: Path) -> bool: ...
    def mission_dir(self, project: Path, mission: str) -> Path: ...

    # ---- reads
    def missions(self, project: Path) -> list[dict]: ...
    def mission_state(self, project: Path, mission: str) -> tuple[list[WPState], dict]: ...
    def wp_lane(self, project: Path, mission: str, wp: str) -> str | None: ...
    def events_mtime(self, project: Path, mission: str) -> float: ...
    def wp_detail(self, project: Path, mission: str, wp: str) -> dict: ...
    def review_cycles(self, project: Path, mission: str) -> dict[str, int]: ...
    def decisions(self, project: Path, mission: str, status: str | None = "open") -> list[dict]: ...
    def merge_dry_run(self, project: Path, mission: str) -> str: ...
    def meta(self, project: Path, mission: str) -> dict: ...
    def created_at(self, project: Path, mission: str) -> str: ...
    def phase_artifact(self, project: Path, mission: str, phase: str) -> dict | None: ...
    def prior_review_files(self, project: Path, mission: str, wp: str) -> list[Path]: ...
    def merge_preview_label(self) -> str: ...

    # ---- WP transitions
    def prepare_action(self, project: Path, mission: str, wp: str, role: str, agent: str, **kw) -> ActionResult: ...
    def submit_for_review(self, project: Path, mission: str, wp: str, actor: str, policy: dict, note: str): ...
    def block(self, project: Path, mission: str, wp: str, actor: str, reason: str): ...
    def resume_blocked(self, project: Path, mission: str, wp: str, actor: str, policy: dict, note: str): ...
    def add_history(self, project: Path, mission: str, wp: str, agent: str, note: str) -> None: ...
    def check_workspace(self, project: Path, mission: str, wp: str) -> Path | None: ...  # where the check runs

    # ---- prompts and permissions
    def phase_prompt(self, project: Path, mission: str, phase: str, brief: str = "",
                     python: bool | None = None) -> str: ...
    def system_note(self, role: str, shell_note: str, service_bin: str) -> str: ...
    def finish_instructions(self, role: str) -> str: ...
    def chat_prompt(self, message: str, service_bin: str) -> str: ...
    def handoff_phase_note(self, old_agent: str, phase: str, mission: str) -> str: ...
    def nudge_prompt(self, wp: str, lane: str, problem: str, role: str) -> str: ...
    def wp_handoff_note(self, role: str, wp: str, workspace: str, old_agent: str) -> str: ...
    def is_phase(self, role: str) -> bool: ...
    def role_group(self, role: str) -> str: ...                     # review | design | closeout | implement
    def filter_allowed(self, rules: list[str]) -> list[str]: ...
    def base_allowed(self, role: str | None = None) -> list[str]: ...
    def deny_rules(self, role: str) -> list[str]: ...
    def review_write_rules(self, sb: "Sandbox") -> list[str]: ...
    def agy_deny_rules(self, role: str) -> list[str]: ...
    def agy_review_write(self, sb: "Sandbox") -> list[str]: ...
    def codex_review_write(self, sb: "Sandbox") -> list[Path]: ...   # dirs a Codex reviewer may write
    def expand_slash_command(self, prompt: str, cwd: Path, agent: str | None = None) -> str: ...
