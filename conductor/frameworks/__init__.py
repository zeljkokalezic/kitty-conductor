"""Spec framework backends. A project is a spec-kitty project (`.kittify/`) or an OpenSpec one (`openspec/`).

Backends are imported lazily: spec_kitty.py imports pipeline.py and kitty.py, which import base.py from here.
"""

from __future__ import annotations

from pathlib import Path

from .base import FrameworkError, PhaseProgress, PhaseSpec, PipelineConfig, WPState  # noqa: F401

FRAMEWORKS = ("spec-kitty", "openspec")
MARKERS = {"spec-kitty": ".kittify", "openspec": "openspec"}


def detect_framework(project: Path, explicit: str | None = None) -> str:
    """The project's framework: `explicit` when given (its marker directory must exist), else the one marker
    directory present. Both present without `framework:` set, or neither, is an error."""
    if explicit is not None:
        if explicit not in FRAMEWORKS:
            raise ValueError(f"{project}: unknown framework {explicit!r} (known: {', '.join(FRAMEWORKS)})")
        if not (project / MARKERS[explicit]).is_dir():
            raise ValueError(f"{project} is not a{'n' if explicit == 'openspec' else ''} {explicit} project "
                             f"(no {MARKERS[explicit]}/)")
        return explicit
    found = [name for name, marker in MARKERS.items() if (project / marker).is_dir()]
    if len(found) == 1:
        return found[0]
    if not found:
        raise ValueError(f"{project} is not a spec-kitty project (no .kittify/) or an OpenSpec project (no openspec/)")
    raise ValueError(f"{project} has both .kittify/ and openspec/: set `framework: spec-kitty` or "
                     "`framework: openspec` on the project")


def pipeline_for(name: str) -> PipelineConfig:
    if name == "openspec":
        from .openspec import OPENSPEC_PIPELINE
        return OPENSPEC_PIPELINE
    from ..pipeline import SPEC_KITTY_PIPELINE
    return SPEC_KITTY_PIPELINE


def all_phase_ids() -> tuple[str, ...]:
    """Every phase any framework has, in a stable order (gates and routing are validated against these)."""
    out: list[str] = []
    for name in FRAMEWORKS:
        out += [p for p in pipeline_for(name).ids if p not in out]
    return tuple(out)


def all_design_phases() -> tuple[str, ...]:
    out: list[str] = []
    for name in FRAMEWORKS:
        out += [p for p in pipeline_for(name).design if p not in out]
    return tuple(out)


def all_phase_roles() -> tuple[str, ...]:
    out: list[str] = []
    for name in FRAMEWORKS:
        out += [p for p in pipeline_for(name).phase_roles if p not in out]
    return tuple(out)
