"""FastAPI dashboard: server-rendered partials, refreshed over SSE, with POST actions."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from markdown_it import MarkdownIt

from .. import config as config_mod
from ..agents import StreamRenderer
from ..health import LOCAL_MODELS
from ..frameworks import FRAMEWORKS, FrameworkError, pipeline_for
from ..kitty import Kitty
from ..runner import Runner
from ..scheduler import Scheduler
from .. import services as services_mod
from .. import pipeline as pl
from ..state import State

HERE = Path(__file__).parent
_MD = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable("table")  # raw HTML off: repo text is data


# spec-kitty's control markers on a line of their own (WAITING_FOR_DISCOVERY_INPUT, …): not for the human.
_MARKER = re.compile(r"^[ \t]*[A-Z]+(?:_[A-Z]+){2,}[ \t]*$", re.M)

UPLOAD_MAX_BYTES = 25 * 1024 * 1024   # per file
UPLOAD_MAX_FILES = 8                  # per message
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*$")


def _safe_segment(value: str) -> str | None:
    """A project/mission/WP/phase name safe to use as one path component (form values are user input)."""
    return value if _SEGMENT.fullmatch(value or "") else None


def _safe_filename(name: str | None) -> str:
    """The uploaded file's own name, made safe for a filename: the path stays inside the uploads dir."""
    clean = re.sub(r"[^A-Za-z0-9._-]", "_", Path(name or "").name.strip())[:120]
    return clean.strip("._") or "file"


async def _save_uploads(root: Path, project: str, mission: str, key: str,
                        files: list[UploadFile]) -> list[dict]:
    """Store attachments under <data>/uploads/<project>/<mission>/<key>/; returns DB/prompt records."""
    if len(files) > UPLOAD_MAX_FILES:
        raise HTTPException(400, f"too many files (max {UPLOAD_MAX_FILES} per message)")
    folder = root / project / mission / key
    folder.mkdir(parents=True, exist_ok=True)
    saved: list[dict] = []
    written: list[Path] = []
    try:
        for f in files:
            raw = await f.read(UPLOAD_MAX_BYTES + 1)   # cap + 1 tells us it is too big without buffering all
            if len(raw) > UPLOAD_MAX_BYTES:
                raise HTTPException(400, f"{_safe_filename(f.filename)} is over "
                                         f"{UPLOAD_MAX_BYTES // 1024 // 1024} MiB")
            name = _safe_filename(f.filename)
            dest = folder / f"{uuid.uuid4().hex[:8]}-{name}"
            dest.write_bytes(raw)
            written.append(dest)
            saved.append({"name": name, "path": str(dest.resolve()),
                          "rel": dest.relative_to(root).as_posix(),
                          "size": len(raw), "type": f.content_type or ""})
    except BaseException:
        for p in written:
            p.unlink(missing_ok=True)
        raise
    return saved


def with_html(item: dict | None) -> dict | None:
    """Agent prose in a transcript is Markdown: send it rendered (raw HTML stays off, so it is escaped)."""
    if not item:
        return item
    if item["kind"] == "multi":
        item["items"] = [with_html(i) for i in item["items"]]
    elif item["kind"] == "text":
        item["html"] = _MD.render(_MARKER.sub("", item["text"]))
    elif item["kind"] == "final":
        head, _, body = item["text"].partition("\n")
        item["head"], item["html"] = head, _MD.render(body) if body.strip() else ""
    return item


# Case-insensitive "recommend", but the option letter must be a capital ("recommend a smaller …" is not A).
_REC = re.compile(r"(?i:recommend(?:ed|s|ation)?)[^\n.]{0,40}?\*{0,2}\b(?:(?i:option)\s+)?([A-J])\b(?![a-z])")


# An option line that itself says it's recommended: "- **B.** A, plus a split … *(I recommend this.)*"
_REC_LINE = re.compile(r"^\s*(?:[-*]\s+)?\**([A-J])[.):]\**\s.*(?i:recommend)", re.M)


def recommended_option(message: str, options: list[str]) -> int | None:
    """The option the agent recommends in its message ("I recommend **B**"), as an index into options."""
    m = _REC_LINE.search(message or "") or _REC.search(message or "")
    if not m:
        return None
    i = ord(m.group(1).upper()) - ord("A")
    return i if 0 <= i < len([o for o in options if o != "Other"]) else None
COLUMNS = [
    ("planned", ("planned",)),
    ("in progress", ("claimed", "in_progress")),
    ("for review", ("for_review",)),
    ("in review", ("in_review",)),
    ("approved", ("approved", "done")),
    ("blocked", ("blocked", "canceled")),
]


def _ago(ts: float | None) -> str:
    if not ts:
        return ""
    s = int(time.time() - ts)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s // n}{unit} ago"
    return f"{s}s ago"


def _clock(ts: float | None) -> str:
    """A reset time: 'at 14:00' today, otherwise 'Mon 14:00'."""
    if not ts:
        return ""
    lt = time.localtime(ts)
    same_day = time.strftime("%Y%m%d", lt) == time.strftime("%Y%m%d")
    return time.strftime("at %H:%M" if same_day else "%a %H:%M", lt)


def _dur(sec: float | None) -> str:
    if sec is None:
        return ""
    sec = int(sec)
    return f"{sec // 3600}h{sec % 3600 // 60:02d}m" if sec >= 3600 else f"{sec // 60}m{sec % 60:02d}s"


def create_app(cfg_path: Path) -> FastAPI:
    cfg = config_mod.load(cfg_path)
    upload_root = (cfg.data_dir / "uploads").resolve()
    state = State(cfg.data_dir / "conductor.db")
    kitty = Kitty(cfg.spec_kitty)
    runner = Runner(state, cfg.data_dir)
    sched = Scheduler(cfg, cfg_path, state, kitty, runner)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        await sched.refresh_missions(force=True)
        task = asyncio.create_task(sched.run_forever())
        yield
        task.cancel()

    app = FastAPI(title="Kitty Conductor", lifespan=lifespan)
    app.state.sched = sched
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    tpl = Jinja2Templates(directory=HERE / "templates")
    tpl.env.filters["ago"] = _ago
    tpl.env.filters["dur"] = _dur
    tpl.env.filters["clock"] = _clock
    # Cache-busting: static URLs carry the files' mtime, so a browser never keeps running stale JS/CSS.
    tpl.env.globals["asset_v"] = lambda: int(max(f.stat().st_mtime for f in (HERE / "static").iterdir()))
    tpl.env.globals["columns"] = COLUMNS
    tpl.env.globals["local_models"] = LOCAL_MODELS
    tpl.env.filters["md"] = lambda text: Markup(_MD.render(text or ""))

    def ctx(request: Request, **kw) -> dict:
        return {"request": request, "cfg": sched.cfg, "health": sched.health,
                "spec_kitty_health": sched.spec_kitty_health, "framework_health": sched.framework_health,
                # Each project's frameworks, primary first (two for a project with .kittify/ and openspec/).
                "frameworks": {p.name: sched.framework_names(p.name) for p in sched.cfg.projects},
                "mixed": {p.name for p in sched.cfg.projects if len(sched.framework_names(p.name)) > 1},
                "initial_phases": {name: pipeline_for(name).initial_phase for name in FRAMEWORKS},
                "usage": sched.usage,
                "usage_next_at": sched.usage_next_at, "limited": sched.limited, **kw}

    def ok(**kw) -> JSONResponse:
        return JSONResponse({"ok": True, **kw})

    def fail(msg: str, status: int = 400) -> JSONResponse:
        return JSONResponse({"ok": False, "error": msg}, status_code=status)

    def _check(project: str) -> None:
        try:
            sched.cfg.project(project)
        except KeyError:
            raise HTTPException(404, f"unknown project {project}")

    def card(project: str, mission: str, w, flags: dict, limit: int = 10) -> dict:
        runs = state.runs(project=project, mission=mission, wp=w.wp_id, limit=limit)
        latest = state.current_run(project, mission, w.wp_id)
        external = ((w.lane in ("claimed", "in_progress") and latest is None)
                    or (w.lane == "in_review" and (latest is None or latest.role != "review")))
        return {"w": w, "runs": runs, "latest": latest, "flag": flags.get(w.wp_id), "external": external}

    async def wp_or_404(project: str, mission: str, wp: str):
        _check(project)
        snap = await sched.snapshot(project, mission)
        w = next((x for x in snap.wps if x.wp_id == wp), None)
        if w is None:
            raise HTTPException(404, f"{wp} not found in {mission}")
        return w

    def reviews(project: str, mission: str, wp: str) -> list[dict]:
        """Every review cycle's feedback for a WP: the framework's artifacts and the conductor's, newest first."""
        files = sched.prior_reviews(project, mission, wp)
        out = []
        for f in reversed(files):
            text = f.read_text(errors="replace")
            body = text.split("---", 2)[2] if text.startswith("---") else text
            head = body[:600].lower()
            verdict = "approved" if ("approved" in head and "changes" not in head) else "changes requested"
            out.append({"name": f.stem, "path": f, "at": f.stat().st_mtime, "body": body, "verdict": verdict,
                        "source": "conductor" if sched.reviews_dir in f.parents else sched.fw(project, mission).name})
        return out

    # ---- pages ---------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    async def overview(request: Request):
        return tpl.TemplateResponse(request, "overview.html", ctx(request))

    @app.get("/m/{project}/{mission}", response_class=HTMLResponse)
    async def board(request: Request, project: str, mission: str):
        _check(project)
        return tpl.TemplateResponse(request, "board.html", ctx(request, project=project, mission=mission))

    @app.get("/m/{project}/{mission}/wp/{wp}", response_class=HTMLResponse)
    async def wp_page(request: Request, project: str, mission: str, wp: str, run: int | None = None):
        await wp_or_404(project, mission, wp)
        detail = await asyncio.to_thread(sched.fw(project, mission).wp_detail, sched.project_path(project), mission, wp)
        runs = state.runs(project=project, mission=mission, wp=wp, limit=1)
        selected = run or (runs[0].id if runs else None)
        return tpl.TemplateResponse(request, "wp.html", ctx(
            request, project=project, mission=mission, wp=wp, detail=detail, selected=selected,
            follow=run is None))

    @app.get("/p/wp/{project}/{mission}/{wp}/runs", response_class=HTMLResponse)
    async def p_wp_runs(request: Request, project: str, mission: str, wp: str, selected: int | None = None):
        runs = state.runs(project=project, mission=mission, wp=wp, limit=50)
        return tpl.TemplateResponse(request, "_wp_runs.html", ctx(
            request, project=project, mission=mission, wp=wp, runs=runs, selected=selected))

    @app.get("/p/wp/{project}/{mission}/{wp}/info", response_class=HTMLResponse)
    async def p_wp_info(request: Request, project: str, mission: str, wp: str):
        w = await wp_or_404(project, mission, wp)
        detail = await asyncio.to_thread(sched.fw(project, mission).wp_detail, sched.project_path(project), mission, wp)
        return tpl.TemplateResponse(request, "_wp_info.html", ctx(
            request, project=project, mission=mission, c=card(project, mission, w, state.flags(project, mission)),
            w=w, detail=detail, reviews=reviews(project, mission, wp)))

    @app.get("/p/wp/{project}/{mission}/{wp}/body", response_class=HTMLResponse)
    async def p_wp_body(request: Request, project: str, mission: str, wp: str):
        """The WP file itself (spec + Activity Log). Live so new Activity Log lines appear without a reload."""
        await wp_or_404(project, mission, wp)
        detail = await asyncio.to_thread(sched.fw(project, mission).wp_detail, sched.project_path(project), mission, wp)
        return tpl.TemplateResponse(request, "_wp_body.html", ctx(request, detail=detail))

    def chat_ctx(project: str, mission: str, wp: str) -> dict:
        # Running ones, and ones that died on their own within the hour (their log says why); a service the human
        # stopped is done with and goes away.
        recent = time.time() - 3600
        svcs = [s for s in state.services(project=project, mission=mission, wp=wp, limit=10)
                if s["status"] == "running" or (s["status"] == "exited" and (s["ended_at"] or 0) > recent)]
        for svc in svcs:
            svc["log_tail"] = services_mod.tail(svc["log_path"], 30) if svc["log_path"] else ""
        cur = state.current_run(project, mission, wp)
        decisions = []
        if sched.is_phase(project, wp, mission):  # open Decision Moments for this phase, as answer cards above the composer
            roles = sched.spec(project, mission).phase_roles
            decisions = [d for d in sched.fw(project, mission).decisions(sched.project_path(project), mission)
                         if d["origin"] == wp or d["origin"] not in roles]
            pending = [m["text"] for m in state.messages(project=project, mission=mission, wp=wp, limit=20)
                       if m["status"] == "pending"]
            for d in decisions:
                d["recommended"] = recommended_option(cur.summary if cur else "", d["options"])
                # Answered and the agent is on it (or the answer is queued): show that, not the options again.
                d["sent"] = bool(cur and cur.active) or any(d["decision_id"] in t for t in pending)
        messages = state.messages(project=project, mission=mission, wp=wp, limit=20)
        for m in messages:  # attachments: the chip links to the stored file (what the agent received)
            for f in m.get("files") or []:
                f["url"] = "/uploads/" + f.get("rel", "")
        return {"messages": list(reversed(messages)),
                "services": svcs, "agent_busy": bool(cur and cur.active), "has_session": bool(cur),
                "flag": state.flags(project, mission).get(wp), "decisions": decisions}

    async def subject_or_404(project: str, mission: str, key: str):
        """A WP, or a mission phase (whose runs and chat are keyed by the phase name)."""
        _check(project)
        if sched.is_phase(project, key, mission):
            return None
        return await wp_or_404(project, mission, key)

    @app.get("/p/wp/{project}/{mission}/{wp}/chat", response_class=HTMLResponse)
    async def p_wp_chat(request: Request, project: str, mission: str, wp: str):
        """Talk to the WP's (or phase's) agent, and the services it started."""
        await subject_or_404(project, mission, wp)
        return tpl.TemplateResponse(request, "_wp_chat.html", ctx(
            request, project=project, mission=mission, wp=wp, **chat_ctx(project, mission, wp)))

    # ---- mission pipeline ------------------------------------------------------
    @app.get("/p/pipeline/{project}/{mission}", response_class=HTMLResponse)
    async def p_pipeline(request: Request, project: str, mission: str):
        _check(project)
        view = await sched.pipeline(project, mission)
        enabled, ap_state = state.autopilot(project, mission)
        return tpl.TemplateResponse(request, "_pipeline.html", ctx(
            request, project=project, mission=mission, view=view, autopilot=enabled, ap_state=ap_state,
            gate_label=pl.gate_label(view["gate"], sched.spec(project, mission)) if view["gate"] else None,
            framework=sched.fw(project, mission).name, last_label=sched.spec(project, mission).phases[-1].label))

    @app.get("/m/{project}/{mission}/phase/{phase}", response_class=HTMLResponse)
    async def phase_page(request: Request, project: str, mission: str, phase: str, run: int | None = None):
        _check(project)
        if not sched.is_phase(project, phase, mission):
            raise HTTPException(404, f"unknown phase {phase}")
        runs = state.runs(project=project, mission=mission, wp=phase, limit=1)
        selected = run or (runs[0].id if runs else None)
        return tpl.TemplateResponse(request, "phase.html", ctx(
            request, project=project, mission=mission, wp=phase, phase=phase, label=sched.spec(project, mission).labels[phase],
            selected=selected, follow=run is None, draft=mission.startswith("draft-")))

    def _artifact(project: str, mission: str, phase: str) -> dict | None:
        return sched.fw(project, mission).phase_artifact(sched.project_path(project), mission, phase)

    @app.get("/p/phase/{project}/{mission}/{phase}/info", response_class=HTMLResponse)
    async def p_phase_info(request: Request, project: str, mission: str, phase: str):
        _check(project)
        if not sched.is_phase(project, phase, mission):
            raise HTTPException(404)
        fw, sp, path = sched.fw(project, mission), sched.spec(project, mission), sched.project_path(project)
        view = await sched.pipeline(project, mission)
        ph = next(x for x in view["phases"] if x["phase"] == phase)
        decisions = fw.decisions(path, mission, None)
        open_d = [d for d in decisions if d["status"] == "open"]
        answered = [d for d in decisions if d["status"] != "open" and d["origin"] == phase]
        gate = view["gate"]
        gate_here = gate and (gate.split(":", 1)[1] == phase)  # after:<this> or before:<this>
        dry_run = await sched.merge_dry_run(project, mission) if phase == "merge" and not ph["state"] == "done" else None
        meta = fw.meta(path, mission) if phase == "accept" else {}
        # Show the prompt the conductor actually sends (mission review skips `spec-kitty review` without Python).
        python = phase != "mission-review" or await asyncio.to_thread(fw.has_python, path)
        return tpl.TemplateResponse(request, "_phase_info.html", ctx(
            request, project=project, mission=mission, phase=phase, label=sp.labels[phase], ph=ph, view=view,
            artifact=_artifact(project, mission, phase), artifact_name=sp.artifacts[phase], open_decisions=open_d,
            answered=answered, gate=gate if gate_here else None,
            gate_label=pl.gate_label(gate, sp) if gate_here else None, framework=fw.name,
            dry_run=dry_run, merge_label=fw.merge_preview_label(), meta=meta, auto=phase in sp.auto_phases,
            command=fw.phase_prompt(path, mission, phase, "<brief>", python)))

    @app.get("/uploads/{path:path}")
    async def upload_file(path: str):
        """The stored attachment itself, for the chip the human clicks (what the agent was told to read)."""
        p = (upload_root / path).resolve()
        if upload_root not in p.parents or not p.is_file():  # no escaping the uploads dir
            raise HTTPException(404)
        return FileResponse(p, headers={"Content-Disposition": f'inline; filename="{p.name}"'})

    @app.post("/api/approve")
    async def api_approve(project: str = Form(...), mission: str = Form(...), gate: str = Form(...)):
        _check(project)
        when, _, phase = gate.partition(":")
        if when not in ("after", "before") or phase not in sched.spec(project, mission).ids:
            return fail(f"unknown gate {gate}")
        await sched.approve(project, mission, gate)
        return ok()

    @app.post("/api/not-bulk-edit")
    async def api_not_bulk_edit(project: str = Form(...), mission: str = Form(...)):
        _check(project)
        await sched.acknowledge_not_bulk_edit(project, mission)
        return ok()

    @app.post("/api/missions/new")
    async def api_new_mission(project: str = Form(...), brief: str = Form(...), framework: str = Form("")):
        """`framework` picks spec-kitty or OpenSpec in a project that runs both; empty: the project's primary."""
        _check(project)
        brief = brief.strip()
        if len(brief) < 10:
            return fail("describe the mission in a sentence or more")
        framework = framework.strip() or None
        runs = sched.framework_names(project)
        if framework is not None and framework not in runs:  # checked before any draft exists
            return fail(f"{project} doesn't run {framework} (it runs {', '.join(runs)})")
        did = await sched.start_mission(project, brief[:20000], framework)
        mission = f"draft-{did}"
        return ok(draft=did, url=f"/m/{project}/{mission}/phase/{sched.spec(project, mission).initial_phase}")

    @app.post("/api/phase/run")
    async def api_phase_run(project: str = Form(...), mission: str = Form(...), phase: str = Form(...)):
        """Start a phase by hand (autopilot off, or after a stop)."""
        _check(project)
        if not sched.is_phase(project, phase, mission):
            return fail(f"unknown phase {phase}")
        if phase in sched.spec(project, mission).auto_phases:  # the conductor does it itself (OpenSpec's local merge)
            state.clear_flag(project, mission, phase)
            done = await sched.run_auto_phase(project, mission, phase)
            if done is None:
                flag = state.flags(project, mission).get(phase)
                return fail(flag["reason"] if flag else "not started: an agent is still working in this project")
            return ok(result=done)
        rid = await sched.dispatch_phase(project, mission, phase)
        if rid is None:
            return fail("not started: another phase is running in this project, or the agent isn't ready")
        return ok(run=rid)

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    async def run_page(request: Request, run_id: int):
        run = state.run(run_id)
        if not run:
            raise HTTPException(404)
        return tpl.TemplateResponse(request, "run.html", ctx(request, run=run))

    @app.get("/runs/{run_id}/prompt", response_class=PlainTextResponse)
    async def run_prompt(run_id: int):
        f = runner.runs_dir / f"{run_id}.prompt.md"
        if not f.exists():
            raise HTTPException(404)
        return f.read_text()

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request):
        return tpl.TemplateResponse(request, "settings.html", ctx(request, saved=False, error=None))

    @app.post("/settings", response_class=HTMLResponse)
    async def settings_save(request: Request, implement: str = Form(...), review: str = Form(...),
                            max_review_cycles: int = Form(...), run_timeout_min: int = Form(...),
                            tick_seconds: int = Form(...), max_nudges: int = Form(...)):
        error = None
        try:
            form = await request.form()
            fallbacks = {name: (str(form.get(f"fallback_{name}") or "").strip() or None)
                         for name in sched.cfg.agents if f"fallback_{name}" in form}
            # Keep design/closeout routing and usage poll interval; update routing, limits and fallbacks.
            new = config_mod.save_routing_and_limits(
                cfg_path, sched.cfg.routing.model_copy(update={"implement": implement, "review": review}),
                sched.cfg.limits.model_copy(update={
                    "max_review_cycles": max_review_cycles, "run_timeout_min": run_timeout_min,
                    "tick_seconds": max(2, tick_seconds), "max_nudges": max_nudges}),
                fallbacks=fallbacks or None)
            sched.cfg.routing, sched.cfg.limits, sched.cfg.agents = new.routing, new.limits, new.agents
            await sched.bump()
            state.log(f"settings saved: implement={implement}, review={review}")
        except Exception as e:
            error = str(e)
        return tpl.TemplateResponse(request, "settings.html", ctx(request, saved=error is None, error=error))

    # ---- partials ------------------------------------------------------------
    @app.get("/p/overview", response_class=HTMLResponse)
    async def p_overview(request: Request):
        rows = []
        for p in sched.cfg.projects:
            for m in sched.missions.get(p.name, []):
                slug = m["mission_slug"]
                snap = sched.snapshots.get((p.name, slug))
                enabled, ap_state = state.autopilot(p.name, slug)
                rows.append({"project": p.name, "mission": m, "snap": snap, "autopilot": enabled,
                             "ap_state": ap_state, "flags": len(state.flags(p.name, slug))})
        active = state.runs(active=True)
        usage = {a: sum(1 for r in active if r.agent == a) for a in sched.cfg.agents}
        return tpl.TemplateResponse(request, "_overview.html", ctx(
            request, rows=rows, active=active, usage=usage, events=state.events(40),
            drafts=state.drafts(pending=True), projects=[p.name for p in sched.cfg.projects],
            recent=state.runs(active=False, limit=15)))

    @app.get("/p/board/{project}/{mission}", response_class=HTMLResponse)
    async def p_board(request: Request, project: str, mission: str):
        _check(project)
        snap = await sched.snapshot(project, mission)
        flags = state.flags(project, mission)
        enabled, ap_state = state.autopilot(project, mission)
        cards = {w.wp_id: card(project, mission, w, flags) for w in snap.wps}
        return tpl.TemplateResponse(request, "_board.html", ctx(
            request, project=project, mission=mission, framework=sched.fw(project, mission).name, snap=snap,
            cards=cards, autopilot=enabled,
            ap_state=ap_state, events=state.events(30, project, mission),
            project_path=sched.project_path(project)))

    @app.get("/p/health", response_class=HTMLResponse)
    async def p_health(request: Request):
        return tpl.TemplateResponse(request, "_health.html", ctx(request))

    @app.get("/p/run/{run_id}", response_class=HTMLResponse)
    async def p_run(request: Request, run_id: int):
        run = state.run(run_id)
        if not run:
            raise HTTPException(404)
        return tpl.TemplateResponse(request, "_run_facts.html", ctx(request, run=run))

    # ---- live updates --------------------------------------------------------
    @app.get("/sse/ticks")
    async def sse_ticks(request: Request):
        async def gen():
            def msg(v: int) -> str:  # version + when the next scheduler tick is due (the live countdown)
                return "data: " + json.dumps({"v": v, "next": sched.next_tick_at}) + "\n\n"
            v = sched.version
            yield msg(v)
            while not await request.is_disconnected():
                nv = await sched.wait_change(v, timeout=15)
                yield msg(nv) if nv != v else ": keepalive\n\n"
                v = nv
        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/sse/runs/{run_id}")
    async def sse_run(request: Request, run_id: int):
        run = state.run(run_id)
        if not run:
            raise HTTPException(404)
        path = runner.log_path(run_id)

        async def gen():
            pos, buf = 0, ""
            renderer = StreamRenderer()
            if run.kind == "chat" and run.info.get("message"):
                yield f"data: {json.dumps({'kind': 'human', 'text': run.info['message']})}\n\n"
            while not await request.is_disconnected():
                if path.exists():
                    with path.open("r", errors="replace") as fh:
                        fh.seek(pos)
                        chunk = fh.read()
                        pos = fh.tell()
                    buf += chunk
                    *lines, buf = buf.split("\n")
                    for line in lines:
                        for item in renderer.feed(line):
                            yield f"data: {json.dumps(with_html(item))}\n\n"
                r = state.run(run_id)
                if r and not r.active and not chunk_pending(path, pos):
                    for item in renderer.flush():
                        yield f"data: {json.dumps(with_html(item))}\n\n"
                    yield f"event: end\ndata: {json.dumps({'status': r.status, 'error': r.error})}\n\n"
                    return
                await asyncio.sleep(0.7)

        return StreamingResponse(gen(), media_type="text/event-stream")

    def chunk_pending(path: Path, pos: int) -> bool:
        return path.exists() and path.stat().st_size > pos

    # ---- actions -------------------------------------------------------------
    async def _guard(coro):
        try:
            result = await coro
        except FrameworkError as e:
            return fail(f"{e.code}: {e.message}")
        except (KeyError, ValueError) as e:
            return fail(str(e))
        await sched.bump()
        return ok(result=result)

    @app.post("/api/autopilot")
    async def api_autopilot(project: str = Form(...), mission: str = Form(...), enabled: str = Form(...)):
        _check(project)
        on = enabled == "1"
        state.set_autopilot(project, mission, on)
        state.log(f"autopilot {'on' if on else 'off'}", project=project, mission=mission)
        await sched.bump()
        return ok()

    @app.post("/api/dispatch")
    async def api_dispatch(project: str = Form(...), mission: str = Form(...), wp: str = Form(...),
                           role: str = Form(...), agent: str = Form(...)):
        _check(project)
        if role not in ("implement", "review") or agent not in sched.cfg.agents:
            return fail("bad role or agent")
        state.clear_flag(project, mission, wp)
        return await _guard(sched.dispatch(project, mission, wp, role, agent))

    @app.post("/api/adopt")
    async def api_adopt(project: str = Form(...), mission: str = Form(...), wp: str = Form(...),
                        agent: str = Form(...)):
        _check(project)
        if agent not in sched.cfg.agents:
            return fail("unknown agent")
        state.clear_flag(project, mission, wp)
        return await _guard(sched.adopt(project, mission, wp, agent))

    @app.post("/api/handoff")
    async def api_handoff(project: str = Form(...), mission: str = Form(...), wp: str = Form(...),
                          agent: str = Form(...)):
        _check(project)
        if agent not in sched.cfg.agents:
            return fail("unknown agent")
        return await _guard(sched.handoff(project, mission, wp, agent))

    @app.post("/api/retry")
    async def api_retry(project: str = Form(...), mission: str = Form(...), wp: str = Form(...)):
        _check(project)
        latest = state.latest_run(project, mission, wp)
        if not latest or latest.active:
            return fail("no finished run to resume")
        flag = state.flags(project, mission).get(wp)
        state.clear_flag(project, mission, wp)
        if latest.is_check:  # a check run has no session to resume: run the check again
            w = await wp_or_404(project, mission, wp)
            if w.lane != "for_review":
                if flag:
                    state.set_flag(project, mission, wp, flag["flag"], flag["reason"])
                return fail(f"{wp} is {w.lane}: the check only runs on a for_review WP (Unblock hands it back)")
            return await _guard(sched.run_check(project, mission, wp))
        problem = f"the orchestrator stopped on this problem: {flag['reason']}" if flag else "please continue."
        return await _guard(sched.nudge(project, mission, wp, latest.id, problem))

    @app.post("/api/runs/{run_id}/stop")
    async def api_stop(run_id: int):
        await asyncio.to_thread(runner.stop, run_id, "stopped from dashboard")
        r = state.run(run_id)
        if r:
            state.log(f"run #{run_id} stopped", level="warn", project=r.project, mission=r.mission, wp=r.wp)
        await sched.bump()
        return ok()

    @app.post("/api/flags/clear")
    async def api_clear(project: str = Form(...), mission: str = Form(...), wp: str = Form(...)):
        state.clear_flag(project, mission, wp)
        state.log("flag dismissed", project=project, mission=mission, wp=wp)
        await sched.bump()
        return ok()

    @app.post("/api/unblock")
    async def api_unblock(project: str = Form(...), mission: str = Form(...), wp: str = Form(...),
                          agent: str = Form(None)):
        _check(project)
        agent = agent or sched.cfg.routing.implement
        if agent not in sched.cfg.agents:
            return fail("unknown agent")
        return await _guard(sched.unblock(project, mission, wp, agent))

    @app.post("/api/usage/refresh")
    async def api_usage_refresh():
        sched.usage_now()
        return ok()

    @app.post("/api/message")
    async def api_message(project: str = Form(...), mission: str = Form(...), wp: str = Form(...),
                          text: str = Form(""), context: str = Form(""),
                          files: list[UploadFile] | None = File(None)):
        _check(project)
        if not _safe_segment(mission) or not _safe_segment(wp):
            return fail("bad mission or work package name")
        text = text.strip()
        if text and context:
            text = context + text
        files = [f for f in (files or []) if f.filename]  # an empty file input still posts a nameless part
        if not text.strip() and not files:
            return fail("empty message")
        if not state.runs(project=project, mission=mission, wp=wp, limit=1):
            return fail("no agent has worked on this WP yet: dispatch one first")
        saved = []
        if files:  # save only once delivery is possible, so a failed post never leaves stray uploads
            try:
                saved = await _save_uploads(upload_root, project, mission, wp, files)
            except HTTPException as e:
                return fail(str(e.detail), e.status_code)
            except OSError as e:
                return fail(f"could not save the file: {e}", 500)
            if not saved and not text.strip():
                return fail("empty message")
        state.add_message(project, mission, wp, text[:20000], files=saved)
        asyncio.create_task(sched.deliver_messages())  # right away if the agent is idle
        await sched.bump()
        return ok()

    def _run_from_header(request: Request):
        rid = request.headers.get("X-Conductor-Run")
        run = state.run(int(rid)) if rid and rid.isdigit() else None
        if not run or not run.active:
            raise HTTPException(403, "only an active agent run may manage services")
        return run

    @app.post("/api/wp/{action}")
    async def api_wp(request: Request, action: str):
        """`kitty-conductor wp submit|approve|reject|block` from inside an agent run (OpenSpec work packages).
        The run in the X-Conductor-Run header names the WP; its role decides what it may do."""
        rid = request.headers.get("X-Conductor-Run")
        run = state.run(int(rid)) if rid and rid.isdigit() else None
        if not run or not run.active:
            return fail("only an active agent run may hand its work package on", 403)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        try:
            result = await sched.wp_command(run, action, note=str(body.get("note") or ""),
                                            reason=str(body.get("reason") or ""),
                                            feedback_file=str(body.get("feedback_file") or ""))
        except FrameworkError as e:
            return fail(f"{e.code}: {e.message}")
        return ok(result=result)

    @app.post("/api/services/start")
    async def api_service_start(request: Request):
        run = _run_from_header(request)
        body = await request.json()
        cmd, cwd = str(body.get("cmd") or "").strip(), Path(str(body.get("cwd") or run.workspace)).resolve()
        ws = Path(run.workspace).resolve()
        if cwd != ws and ws not in cwd.parents:
            return fail(f"services run inside the WP's workspace ({ws})")
        if not services_mod.allowed(cmd, sched.cfg.permissions.service_commands):
            return fail(f"`{cmd}` is not an allowed service command (allowed: "
                        f"{', '.join(sched.cfg.permissions.service_commands)})")
        svc = await asyncio.to_thread(sched.services.start, project=run.project, mission=run.mission, wp=run.wp,
                                      run_id=run.id, cmd=cmd, cwd=str(cwd), name=body.get("name"))
        state.log(f"{run.agent} started service {svc['id']}: {cmd}", project=run.project, mission=run.mission,
                  wp=run.wp)
        await sched.bump()
        return ok(service=svc)

    @app.get("/api/services")
    async def api_services(request: Request):
        run = _run_from_header(request)
        return ok(services=state.services(project=run.project, mission=run.mission, wp=run.wp))

    @app.get("/api/services/{sid}")
    async def api_service(sid: int, lines: int = 40):
        await asyncio.to_thread(sched.services.refresh)
        svc = state.service(sid)
        if not svc:
            return fail("no such service", 404)
        return ok(service=svc, log=services_mod.tail(svc["log_path"], lines) if svc["log_path"] else "")

    @app.post("/api/services/{sid}/stop")
    async def api_service_stop(sid: int):
        svc = state.service(sid)
        if not svc:
            return fail("no such service", 404)
        await asyncio.to_thread(sched.services.stop, sid)
        state.log(f"stopped service {sid}: {svc['cmd']}", project=svc["project"], mission=svc["mission"], wp=svc["wp"])
        await sched.bump()
        return ok(service=state.service(sid))

    @app.post("/api/refresh")
    async def api_refresh():
        await sched.refresh_missions(force=True)
        for key in list(sched.snapshots):
            sched.invalidate(*key)
        await sched.bump()
        return ok()

    return app
