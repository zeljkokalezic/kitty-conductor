"""Spec framework backends. A project is a spec-kitty project (`.kittify/`), an OpenSpec one (`openspec/`), or both:
then each mission belongs to one of them (spec-kitty's kitty-specs/ or OpenSpec's openspec/changes/).

Backends are imported lazily: spec_kitty.py imports pipeline.py and kitty.py, which import base.py from here.
"""

from __future__ import annotations

from pathlib import Path

from .base import FrameworkError, PhaseProgress, PhaseSpec, PipelineConfig, WPState  # noqa: F401

FRAMEWORKS = ("spec-kitty", "openspec")
MARKERS = {"spec-kitty": ".kittify", "openspec": "openspec"}
BOTH = "both"   # `framework: both`: run every framework the project has


def detect_frameworks(project: Path, explicit: str | None = None) -> list[str]:
    """The frameworks a project runs, in FRAMEWORKS order. `explicit` pins one (its marker directory must
    exist); `both` asks for both. Omitted: every framework whose marker directory is present, so a project
    with both .kittify/ and openspec/ runs spec-kitty missions and OpenSpec changes side by side."""
    if explicit is not None:
        if explicit == BOTH:
            missing = [MARKERS[n] for n in FRAMEWORKS if not (project / MARKERS[n]).is_dir()]
            if missing:
                raise ValueError(f"{project}: `framework: both` needs {' and '.join(m + '/' for m in missing)}")
            return list(FRAMEWORKS)
        if explicit not in FRAMEWORKS:
            raise ValueError(f"{project}: unknown framework {explicit!r} "
                             f"(known: {', '.join(FRAMEWORKS)}, or {BOTH})")
        if not (project / MARKERS[explicit]).is_dir():
            raise ValueError(f"{project} is not a{'n' if explicit == 'openspec' else ''} {explicit} project "
                             f"(no {MARKERS[explicit]}/)")
        return [explicit]
    found = [name for name, marker in MARKERS.items() if (project / marker).is_dir()]
    if not found:
        raise ValueError(f"{project} is not a spec-kitty project (no .kittify/) or an OpenSpec project (no openspec/)")
    return found


def detect_framework(project: Path, explicit: str | None = None) -> str:
    """The project's primary framework: the one new missions use unless the human picks another."""
    return detect_frameworks(project, explicit)[0]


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
