# Kitty Conductor

**A local software factory for solo devs.** A thin orchestrator and dashboard for
[spec-kitty](https://github.com/spec-kitty/spec-kitty) missions. It drives a mission **from a one-line
brief to its retrospective** using spec-kitty's own commands. You answer the agents' questions and
approve at the gates you choose.

![Overview](docs/screenshots/overview.png)

## How it works
```mermaid
sequenceDiagram
    actor You
    participant C as Kitty Conductor
    participant P as Phase agents
    participant S as spec-kitty
    participant I as Implementer agent
    participant R as Reviewer agent

    You->>C: one-line brief (New mission)
    loop Specify → Plan → Tasks → Analyze<br/>fresh agent session per phase
        C->>P: run the phase command
        P->>S: write specs, plans, work packages
        P-->>You: questions (question cards)
        You-->>P: answers
        C-->>You: gate — Approve
    end
    loop per work package, until all approved
        C->>I: agent action implement (worktree prepared)
        I->>S: build, then move-task → for_review
        I-->>You: playtest or judgment call (WP chat)
        You-->>I: your answer
        opt project has a check_command
            C->>C: run it in the worktree
            C-->>I: on failure: the output, fix it (no review yet)
        end
        C->>R: agent action review
        alt requirements met
            R->>S: move-task → approved
        else changes needed
            R->>S: review-feedback-N.md → planned (fix mode)
        end
    end
    C-->>You: merge gate — dry run shown, Approve
    You->>C: approve
    C->>S: accept → merge (never pushes)
    C->>P: mission review → retrospective
```

The conductor reads where a mission is from spec-kitty's own artifacts and decides who runs when.
Work packages move through the lanes below; the conductor steps in only when something goes wrong:

```mermaid
stateDiagram-v2
    planned --> in_progress: agent action implement (worktree prepared)
    in_progress --> for_review: agent moves the WP on
    for_review --> for_review: check_command fails · implementer fixes
    for_review --> in_review: agent action review (after the check passes)
    in_review --> approved: reviewer approves
    in_review --> planned: review-feedback-N.md (fix-mode prompt) · escalated to a stronger agent after N
    in_progress --> blocked: stuck run · max review cycles
    for_review --> blocked: stuck run · max review cycles · max check failures
    blocked --> in_progress: you unblock or message the agent
    approved --> [*]: all WPs done → accept
```

## What it does
- **Full mission pipeline.** Specify → Plan → Tasks → Analyze → Build → Accept → Merge → Mission review → Retro,
  each phase run in a fresh agent session, with approve gates where you want them.
- **Autonomous WP loop.** Work packages are dispatched to headless agents: one implements, another reviews,
  rework comes back. The conductor watches the lanes, reads the outcome, and steps in only when something goes wrong.
- **Human in the loop, your way.** Decision moments appear as question cards, gates have Approve buttons,
  and any agent can ask you a question mid-run. You answer in the browser, and you can attach files
  (screenshots, logs, sample data) to a message so the agent can read them.
- **Sandboxed by default.** No bypass flags: implementers get `acceptEdits` plus an allowlist, reviewers can't
  write code at all, and spec-kitty commands are scoped per role.
- **Test gate before review.** Set a project's `check_command` (for example `npm run check`) and the conductor
  runs it in the worktree after each hand-off. A failure goes straight back to the implementer with the output,
  so no reviewer spends a session on a build that doesn't pass.
- **Escalation after rejections.** When a local-model implementer's work package keeps coming back from review,
  a stronger agent (for example `claude`) takes it over instead of the WP waiting blocked for you. Off unless
  configured.
- **Safety rails.** Review-cycle budgets, stalled-agent nudges, usage-limit awareness for local model servers
  with automatic handoff to a fallback agent, one dispatch at a time per WP and per worktree.
- **More than Claude.** First-class support for the Google Antigravity CLI (`agy`) and OpenAI's Codex CLI
  (`codex`) alongside Claude Code and local-model wrappers; any agent can name a `fallback` that takes over
  while it is at its usage limit.

## Screenshots
| | |
|---|---|
| ![Mission board](docs/screenshots/mission.png) | ![WP detail](docs/screenshots/wp.png) |
| **Mission board** — phase strip, WP lanes, autopilot toggle | **WP detail** — chat with the agent, reviews, services |
| ![Run transcript](docs/screenshots/run.png) | ![Settings](docs/screenshots/settings.png) |
| **Live run transcript** — every agent run streamed over SSE | **Settings** — routing, limits and tool allowlists, editable live |

## Install
Requires Python 3.11+, the [Claude Code CLI](https://docs.anthropic.com/en/docs/claude-code) (and the
`spec-kitty` CLI on your `PATH`).

```bash
git clone https://github.com/zeljkokalezic/kitty-conductor.git
cd kitty-conductor
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
```

## Run
Point a `conductor.yaml` at your project(s) and start the dashboard:

```bash
./start.sh    # starts the server and follows its log; http://127.0.0.1:9300
```

`start.sh` strips any `ANTHROPIC_*`/`CLAUDE*` environment variables before
launching, so agents it spawns never inherit a local-model base URL or auth
from the calling shell. The server runs detached in its own session: **Ctrl+C**
stops the log tail only, and `./stop.sh` stops the server. `./start.sh -d`
starts it detached and returns immediately. Logs go to
`.conductor/server.log`.

Or run it directly:

```bash
.venv/bin/kitty-conductor serve --config conductor.yaml   # http://127.0.0.1:9300
```

A minimal config:

```yaml
projects:
  - path: /path/to/your/game     # a repo with spec-kitty set up

agents:
  claude:
    binary: claude
    max_parallel: 2

routing:
  implement: claude
  review: claude                 # must differ from implement

limits:
  max_review_cycles: 3
  max_nudges: 1
  run_timeout_min: 60
  tick_seconds: 5

data_dir: .conductor
port: 9300
```

Configure projects, agents, routing, limits, tool allowlists and the policy in `conductor.yaml`.
Routing and limits can also be edited from `/settings`. Per-mission autopilot is off by default;
toggle it on the overview or the mission board.

### New missions
Use **New mission** on the overview: write a one-line brief (or paste a plan) and the specify agent
interviews you on the mission page.

### Tests
```bash
.venv/bin/pytest -q
```

## Local model agents (Strata and Project Maya)

### Why hybrid inference
The main motivation: a frontier model is worth its price on the work that needs judgment — the spec,
the plan, the review, the checks — while implementation is the bulk of the tokens and doesn't need one.
So the local model implements and the frontier model reviews, and the money goes where it changes
outcomes.

This works because a good local model is now fast and capable enough to carry the implementation load.
On one machine (single RTX 3090, 256GB DDR4 in octa-channel, Threadripper PRO):

| | |
|---|---|
| model | Qwen4-35B-A3B (MoE, 3B active), UD Q4_K_XL quant |
| decode | ~150–250 tok/s per request (~120 tok/s lifetime average) |
| prefill | ~4,700 tok/s |
| first token | <1s on a 90K-token prompt — the conversation cache reuses almost all of it |

The numbers come from the Strata app itself: `http://127.0.0.1:47831/api/native` exposes `metrics`
with lifetime totals (`output_tokens` / `decode_ms`), per-request `tok_s` and `prefill_tok_s_mean`,
plus GPU/RAM utilization — enough to measure your own setup instead of trusting benchmarks.

### The wrappers
Any agent in `conductor.yaml` is just a binary that speaks the Claude Code CLI. A local model becomes
a first-class agent with a two-line wrapper that points Claude Code at the local server instead of
Anthropic. Two setups work well today:

- **[Strata](https://github.com/Niko1221/Strata)** — a desktop app that loads models locally. It
  picks a new port and API key on every load, so the `claude-strata` wrapper looks them up each time.
- **[Project Maya](https://github.com/mw00/project-maya)** — a local inference server on a fixed
  address and key, so `claude-maya` needs no discovery.

```yaml
# conductor.yaml — a local agent is an ordinary agent with a health probe
agents:
  claude-strata:
    binary: claude-strata
    health: strata            # don't dispatch unless a Strata model is loaded
    max_parallel: 1           # one local model
  claude-maya:
    binary: claude-maya
    health: maya              # don't dispatch unless Maya's server has a model loaded
    max_parallel: 1
```

`health: strata` / `health: maya` makes the conductor probe the local server
(`http://127.0.0.1:47831/api/native` and `http://127.0.0.1:8080/v1/models`) before every dispatch:
no model loaded, no runs. The agent pill on the overview shows what's loaded.

The wrappers are thin: only `ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN` are set. No model name is
sent, so Claude Code sends its default Claude model name and the local server answers with whatever
model it has loaded. Auto mode's permission check then runs against that same local model, not
Anthropic's.

```sh
#!/bin/sh
# claude-strata — find the model the Strata app has loaded, then exec Claude Code against it.
set -eu
info=$(curl -s --max-time 5 http://127.0.0.1:47831/api/native | python3 -c '
import json, os, sys
d = json.load(sys.stdin)
ready = [i for i in d.get("instances") or [] if i.get("status") == "ready"]
if not ready:
    sys.exit("No model is loaded in the Strata app. Load one, then run this again.")
i = ready[0]
cfg = json.load(open(os.path.expanduser("~/.strata/data/native-instances/%s.json" % i["id"])))
print(i["port"], cfg["api_key"], i["apiModelId"])
') || { echo "Strata app is not running or no model is loaded." >&2; exit 1; }
set -- $info "$@"
port=$1 key=$2; shift 2
export ANTHROPIC_BASE_URL="http://127.0.0.1:$port"
export ANTHROPIC_AUTH_TOKEN="$key"
exec claude "$@"
```

```sh
#!/bin/sh
# claude-maya — Project Maya listens on a fixed port and key; nothing to discover.
set -eu
export ANTHROPIC_BASE_URL="http://127.0.0.1:8080"
export ANTHROPIC_AUTH_TOKEN="maya"
exec claude "$@"
```

Put both on your `PATH` (e.g. `~/.local/bin`) and reference them as `binary:` in `conductor.yaml`.
Local agents are free to run as much as you like — a good fit for `routing.implement`, with a hosted
Claude agent as the reviewer (`routing.review` should differ from `implement`; pick a stronger agent
for review — if the reviewer is at its usage limit and no other agent can take over, the implementer
self-reviews its own work package to avoid a stall, but that is no substitute for a strong reviewer).

## Antigravity agent (agy)

The Google Antigravity CLI is a first-class agent, not a wrapper. Setting `binary: agy` is enough — the
adapter is inferred from the binary name (or set explicitly with `adapter: agy`):

```yaml
agents:
  antigravity:
    binary: agy
    adapter: agy              # optional; inferred from the binary name
    max_parallel: 1
```

The conductor runs `agy` headless over stream-json (`--input-format stream-json --output-format
stream-json`), translates the per-role permissions and sandbox into a per-run `--settings` file (no
bypass flags — implementers get `accept-edits` with an allowlist, reviewers still can't write code),
expands `/spec-kitty.<phase>` workflow prompts itself, and captures `agy`'s server-assigned
`conversation_id` so WP chat and nudges resume the same conversation. Its runs render live in the
transcript like Claude's.

Quota is tracked from `agy usage --json` and shown in the agent pill alongside Claude's. `RESOURCE_EXHAUSTED`
/ `429` errors in a run log mark the agent limited, exactly like Claude's plan limit. With API-key auth
(`GEMINI_API_KEY`) usage checking is unavailable and the agent is treated as ready without quota windows.

## Codex agent (codex)

OpenAI's [Codex CLI](https://github.com/openai/codex) is a first-class agent too. Install it
(`npm install -g @openai/codex`), sign in once with `codex login` (your ChatGPT plan, or an API key), and
add it with `binary: codex`; the adapter is inferred from the binary name (or set `adapter: codex`):

```yaml
agents:
  codex:
    binary: codex
    adapter: codex            # optional; inferred from the binary name
    # model: <name>         # optional; Codex's own default otherwise
    max_parallel: 1
```

The conductor runs `codex exec --json` headless with the prompt on stdin, and resumes a WP's session with
`codex exec resume <thread_id>` for chat, nudges and held runs. Its runs render live in the transcript
(messages, shell commands with their output, file edits, token counts). `/spec-kitty.<phase>` prompts are
expanded from spec-kitty's Codex skills (`.agents/skills/spec-kitty.<phase>/SKILL.md`, installed by
`spec-kitty init --ai codex`), since `codex exec` doesn't expand them itself. For OpenSpec, add `codex` to
`openspec init --tools`.

Codex has no command allowlist, so the run's sandbox is enforced by Codex's own sandbox instead, as a
per-run permission profile passed with `-c`:

- **Files.** Everything is readable; only the run's own folders are writable: the worktree (for
  reviewers too, so their builds and tests can write output and caches there, as Claude reviewers' shell
  commands can; their instructions say not to edit the code under review); the run's scratch folder; a
  reviewer's feedback folder (the mission's whole `tasks/` folder for spec-kitty, as for agy, since Codex
  can't narrow it to the feedback files; OpenSpec's feedback folder). The mission's spec documents stay
  read-only, as with the other agents.
- **Commits.** Codex keeps `.git` read-only even inside a writable worktree, so `git commit`, spec-kitty
  commands that commit and `kitty-conductor` commands need escalation. The run's instructions tell Codex to
  ask for it, and Codex's automatic reviewer (`approval_policy = "on-request"`,
  `approvals_reviewer = "auto_review"`) approves or declines each request; no human is asked.
- **Pushes** are blocked for every command, escalated or not: the run's environment passes git config
  (`GIT_CONFIG_PARAMETERS`, also set through Codex's `shell_environment_policy`) that rewrites every push
  URL, and each remote's own URL and `pushurl`, to a scheme git can't use. Fetches work. Two cases aren't
  covered: a remote whose `pushurl` is the start of a fetch URL (its own, another remote's or a
  submodule's), and a push to a URL typed on the command line
  when your own git config has a `pushInsteadOf` rule for it. There the run's instructions and Codex's
  automatic reviewer are what stop a push.
- **Network** follows `policy.network_mode` (`enabled` by default).

Usage is read from Codex's app server (`codex app-server`, `account/rateLimits/read`), which needs no extra
credentials, and the pill shows the plan's 5-hour and weekly windows. "You've hit your usage limit" errors
in a run log mark the agent limited until the time Codex names, like Claude's plan limit. With API-key
sign-in, or a plan that reports no windows, the agent is treated as ready; a quota error in a run then marks
it limited for 15 minutes (or until the time the error names), so its fallback takes over and the cut-off
run is retried after that. Antigravity with an API key works the same way.

How it differs from the other agents:

- Claude's per-role allowlists and deny rules (`permissions.*` in `conductor.yaml`) don't apply: Codex
  can run any command its sandbox allows, and the escalated ones are judged by Codex's automatic reviewer
  rather than matched against a list. For example the deny on `spec-kitty merge` outside the merge phase
  isn't enforced for Codex; the run's instructions still say what each role may do.
- Runs report tokens, not cost.
- The conductor's instructions go in as Codex `developer_instructions` when a session starts; a resumed
  session keeps the ones it started with.

## Fallback on usage limit

Any agent can name another configured agent as its `fallback`, editable in `/settings`:

```yaml
agents:
  claude:
    binary: claude
    max_parallel: 2
    fallback: antigravity     # take over while claude is at its plan limit
```

While an agent is `limited`, new dispatches (WPs and phases) route to its fallback, and runs the limit
cut off mid-turn — plus queued chat messages — are **handed off** to it with a note to pick up whatever
artifacts were already written. The fallback must be healthy (a local agent's model loaded), not itself
limited, and it consumes one of its `max_parallel` slots. Self-fallbacks and cycles are rejected at
config load. Once the primary's quota resets, new work routes back to it automatically; with no usable
fallback, work is held (and the WP says why it waits) instead of being silently skipped.

**Self-review when the reviewer is out of quota.** Normally a WP is not reviewed by its own implementer,
but when the routed reviewer is at its usage limit and the only available fallback *is* the implementer,
the conductor makes an exception: the implementer reviews (or finishes reviewing) its own WP right away
rather than stalling the whole build until the limit clears. Once quota resets, reviews route back to the
proper reviewer. Still, prefer a **smarter agent for review** — self-review is a stall-breaker, not a
quality guarantee: route `routing.review` to your strongest agent, and point its fallback chain at
someone else where you can.

## Escalation after review rejections
Most rejections of a local model's work are capability limits, not spec problems. Give the implementer an
`escalation` and, after `after` rejections of a work package, the escalation agent takes the WP over instead of
the implementer reworking it until `max_review_cycles` blocks it. It works the same for spec-kitty and OpenSpec
projects; without an `escalation` nothing changes.

```yaml
agents:
  claude-strata:
    binary: claude-strata
    escalation:
      to: claude              # who takes over
      after: 2                # review rejections first (default 2; must be below limits.max_review_cycles)
      reviewer: antigravity   # who reviews the escalated WP when `to` is also the reviewer (optional)
      when_limited: block     # `to` out of quota with no fallback: block the WP (default) or wait

projects:
  - path: /path/to/project
    escalation: {to: codex, after: 1}   # this project's own; `escalation: false` turns it off here
```

- **Which escalation.** The routed implementer's (`routing.implement`), unless the project sets its own.
- **What counts.** Review rejections only (spec-kitty's review cycles, OpenSpec's `wp reject`), minus any an
  **Unblock** forgave. Failed checks of the test gate never count: they don't reach a reviewer.
- **The hand-over.** A fresh session of the escalation agent gets the framework's rework prompt (spec-kitty's
  fix mode, OpenSpec's rework section) plus a note that the WP was escalated, why, and the files of every
  earlier review cycle. It shows as an `escalate` run on the WP and in its Activity Log. Further rejections are
  reworked by the same agent (if `to`'s fallback took over while `to` was out of quota, `to` itself takes over
  once its quota is back, with the same note); `max_review_cycles` still blocks the WP for you, so with `after: 2` and
  `max_review_cycles: 3` the stronger agent gets one round (raise `max_review_cycles` for more).
- **Who reviews.** A WP is never reviewed by the agent that implemented it while someone else can: when `to` is
  the reviewer, the review goes to `reviewer`, else to the first available agent in the reviewer's fallback
  chain, and waits while that one is busy, unhealthy or out of quota. Config load refuses an escalation to the
  reviewer with neither.
- **Usage limits.** It costs the escalation agent's quota. When that agent is out of quota, its `fallback` takes
  over if there is one (never the implementer it replaces); otherwise the WP is blocked for you
  (`when_limited: block`, today's behaviour at the limit) or waits for the quota (`when_limited: wait`). An
  escalated run the limit cuts off mid-turn is handed to a fallback or held, never back to the implementer.
- **Unblock** forgives the rejections, so the routed implementer gets the next round again, and escalation
  follows after `after` new rejections.
- `/settings` shows each project's escalation; change it in `conductor.yaml`.

## The pipeline
```
Specify → Plan → Tasks → Analyze → Build (WP loop) → Accept → Merge → Mission review → Retro
   ✔ approve  ✔ approve  ✔ approve                              ✔ approve (dry run shown)
```
| phase | runs (in a fresh agent session) | done when |
|---|---|---|
| Specify | `/spec-kitty.specify <brief>` (missions are created with `--topology lanes`) | `spec.md` exists, and the agent confirmed `PHASE COMPLETE` |
| Plan | `/spec-kitty.plan` | `plan.md` exists, and the agent confirmed `PHASE COMPLETE` |
| Tasks | `/spec-kitty.tasks` | finalize-tasks has written WP status |
| Analyze | `/spec-kitty.analyze` | `analysis-report.md` |
| Build | the WP loop below | every WP approved |
| Accept | `/spec-kitty.accept` | `meta.json` has `accepted_by` |
| Merge | `/spec-kitty.merge` (never pushes) | every WP `done` |
| Mission review | the `spec-kitty-mission-review` skill (`spec-kitty review`; skipped on projects without Python sources, whose dead-code gate would write a false `fail`) | `mission-review-report.md`, or the hand-written `mission-review.md` |
| Retrospective | the `spk-gate-retrospective` skill (`spec-kitty retrospect create`) | `retrospective.yaml` |

How the pipeline works:
- **Where a mission is** comes from spec-kitty's own artifacts, the same signals as
  `orchestrator-api design-status`. Missions designed outside the conductor join at their current phase.
- **Gates:** `gates.pause_after` (default: specify, plan, tasks) and `gates.pause_before` (default: merge)
  in `conductor.yaml`. The mission page shows each gate with an **Approve** button. The merge gate shows
  `spec-kitty merge --dry-run`.
- **Questions:** phase commands are conversations. An agent that needs you writes the question as its last
  message and ends its turn. Open Decision Moments appear as **question cards** (click an option, or answer in
  your own words). Either way, the phase page's chat resumes the agent's session with your answer.
- **New missions:** use **New mission** on the overview. The draft is followed until spec-kitty names the
  mission, including when the agent recreates it.
- **Routing:** `routing.design` and `routing.closeout` default to the reviewer agent. Implementation stays
  with `routing.implement`.
- **One phase run per project at a time.** Phases share the main checkout and its git commits. Nothing
  starts while any agent is still working on the mission.

## OpenSpec projects
A project can use [OpenSpec](https://github.com/Fission-AI/OpenSpec) instead of spec-kitty. The conductor
detects the framework from the project's marker directory (`.kittify/` for spec-kitty, `openspec/` for
OpenSpec), so one `conductor.yaml` can mix both, and one repo can have both:

```yaml
projects:
  - path: /path/to/game            # .kittify/ → spec-kitty
  - path: /path/to/service         # openspec/ → OpenSpec
    openspec_split_threshold: 6    # tasks needed before a change is split into one WP per section
  - path: /path/to/app             # .kittify/ and openspec/ → both, side by side
  - path: /path/to/legacy          # both marker directories, but only OpenSpec's changes run here
    framework: openspec            # spec-kitty | openspec | both (omitted: every marker present)

openspec: openspec                 # the CLI (npm install -g @fission-ai/openspec), checked on /p/health
```

**A project with both.** Its spec-kitty missions (`kitty-specs/`) and OpenSpec changes
(`openspec/changes/`) are listed together on the overview, each with its framework's badge, and each runs
through its own framework's pipeline, lanes, gates and agent prompts. The New mission form gets a flow
picker (*Project default* is spec-kitty, the first framework the project has). If both frameworks have a
mission with the same name, the conductor follows the spec-kitty one and logs a warning: rename one to run
both. Phases still run one at a time per project, whichever framework they belong to, since they share the
main checkout.

Set the project up with `openspec init --tools claude --scope project` (add `antigravity` for agy, `codex` for Codex), so its
skills live in the repo. An OpenSpec change runs through a shorter pipeline:

```
Propose → Build (WP loop) → Merge → Archive
  ✔ approve            ✔ approve (dry run shown)
```
| phase | runs | done when |
|---|---|---|
| Propose | `/openspec-propose <brief>` | `openspec status` says planning is complete and the agent confirmed `PHASE COMPLETE` (Build needs the change dir committed) |
| Build | the WP loop, in a worktree on branch `openspec/<change>` | every WP approved |
| Merge | the conductor itself: `git merge --no-ff openspec/<change>` into the branch the change started from, then removes the worktree and the branch (never pushes) | every WP `done` |
| Archive | `openspec archive <change> --yes`, then a commit | the change is under `openspec/changes/archive/` |

- **Work packages:** a change with fewer than `openspec_split_threshold` tasks, or a single `## N.` section,
  is one WP. A larger one gets a WP per numbered section of `tasks.md`, each depending on the one before.
  The split is fixed when the first WP starts; sections added later join the last WP.
- **Lanes** live in the conductor's database, not in the repo. Agents move their WP with
  `kitty-conductor wp submit | approve | reject --feedback-file F | block --reason R`; the conductor checks
  the run's role, and `submit` refuses until the WP's tasks are ticked, the worktree is clean and there is a
  new commit. Review feedback is kept under `<data_dir>/reviews/<project>/<change>/`.
- **Gates:** `after:propose` and `before:merge` by default. Gates on phases a framework lacks never apply, and a
  `pause_after` or `pause_before` list that names none of a framework's phases (one written for spec-kitty only)
  leaves that framework its own defaults. An empty list still means no gates.

## The WP loop (Build)
It watches every work package (WP) and dispatches headless agents: implementation goes to one agent,
review to another, and rework comes back.

Agents work the **native spec-kitty way**, the same flow as the `spec-kitty-implement-review` skill.
The conductor decides who works on what and when, and stays out of the work itself:

- **Native prompts.** To dispatch, the conductor runs `spec-kitty agent action implement|review WPxx
  --mission M --agent <agent>`, which is exactly what `/spec-kitty.implement` and `/spec-kitty.review` run.
  That claims the WP and prepares its worktree. It also writes spec-kitty's own agent prompt:
  - fix mode on rework, built from the review artifact;
  - the anti-pattern checklist and baseline test results on review.

  The agent starts in that worktree with the prompt, so it never needs to run the slash command itself.
- **Agents hand the WP on themselves:** `mark-status`, then `move-task --to for_review`; a reviewer runs
  `move-task --to approved`, or writes `review-feedback-N.md` and runs `move-task --to planned
  --review-feedback-file …`. spec-kitty's gates (unchecked subtasks, uncommitted work, `kitty-specs/`
  changes on lane branches, the pre-review regression gate) apply to agents exactly as to people.
- **The conductor reads the outcome from the lane** after each run, writes one Activity Log line per
  hand-off, and steps in only when something went wrong:
  - it resumes the session once if the WP didn't move;
  - as a last resort for an implementer, it attempts the `for_review` hand-off itself;
  - otherwise it flags the WP for you.

  Its own lane changes (block, unblock, that fallback) go through `orchestrator-api` with `--policy`.
- **Review policy.** Reviewers request changes only when a requirement or acceptance criterion is unmet
  or the output is wrong. Hardening ideas are approved as follow-ups; this keeps an open-ended requirement
  from turning into an endless rejection loop. Each review lists the earlier review cycles to re-check.
- **Sandbox, no bypass flags.**
  - **Implementers** run with `acceptEdits` and an allowlist.
  - **Reviewers** run in default mode. The only files they can write are their `review-feedback-N.md`
    and their scratch folder, so they can't change code.
  - **Mission docs** are readable but not editable.
  - **Scratch:** each run gets its own folder.
  - **spec-kitty commands are scoped per role.** Implementers can only move a WP to `for_review` or
    `blocked`. The allowlists are globs, so the conductor also checks the outcome: an implementer that
    leaves its own WP `approved` is flagged.

```
planned ─action implement─▶ in_progress ─agent: mark-status, move-task─▶ for_review
for_review ─action review─▶ in_review ─agent: move-task─▶ approved
                                         └─ review-feedback-N.md ─▶ planned ─▶ rework (fix-mode prompt)
```

## Test gate before review
Give a project a `check_command` and no reviewer starts until it passes. It works the same for spec-kitty
and OpenSpec projects; a project without one behaves exactly as before.

```yaml
projects:
  - path: /path/to/your/game
    check_command: npm run check   # any shell command; exit 0 means it passed
    check_timeout_min: 20          # still running after this: counts as a failure (default 20)
    max_check_failures: 3          # failed checks in a row before the WP is blocked (default 3)
```

- **When.** Each time a WP reaches `for_review` (the implementer handed it on, the conductor's own
  `for_review` fallback, or you moved it there), the conductor runs the command in the WP's worktree with
  `sh -c`, `CI=1` set and the conductor's own permissions. It is a run of its own, `#N check`, with its output
  shown live on the WP page and `/runs/<id>` like an agent's transcript. Nothing else runs in that worktree
  meanwhile.
- **Pass.** The review starts as usual.
- **Fail.** The implementer's own session is resumed with the command, its exit code and the end of its output.
  The WP stays `for_review` (no review cycle is spent and spec-kitty's rejection count doesn't move): the
  implementer fixes and commits, and when its turn ends the check runs again. A check that runs past
  `check_timeout_min` is stopped and counts as a failure.
- **Limit.** After `max_check_failures` failures in a row the WP is moved to `blocked` and flagged for you.
  **Unblock** starts a fresh implementer session with a fresh check budget. A passed check, a review, or a reply
  to your message also starts a new count.
- **You stay in charge.** **Stop** on a running check (or on the implementer's fix session) flags the WP instead
  of counting a failure, and **Retry** runs the check again while the WP is `for_review`. A fix session the
  usage limit cuts off waits for quota instead of spending a failed check. The **Review** button on a `for_review` card still starts a review straight away.
- `/settings` lists each project's check command and limits; change them in `conductor.yaml` (the server reads
  them at start).

## Talking to an agent
Some stops need a person: a playtest, a benchmark on real hardware, a judgment call. The message box on
the WP detail page (or **Reply to agent →** on a flagged card) sends your text to that WP's agent by
**resuming its own session**, so it keeps its full context.
- A message to a busy agent is queued and delivered when its current run ends.
- A blocked WP is reopened (`blocked → in_progress`) when you message its implementer, so the agent can
  hand it on once you say you're done.
- When the agent replies without handing the WP on, the conductor doesn't nudge it. The WP is flagged
  *waiting for you* until you answer.
- **Attach files** in the composer (WP chat and every phase page): use the 📎 picker or drop them on the
  box. The conductor stores them under `.conductor/uploads/`, names their absolute paths in the agent's
  prompt, and shows them as chips you can open.
- Your messages are also written to the WP's Activity Log.

**Services.** A headless agent can't keep a process alive. So for a dev server, preview or benchmark, it
runs `kitty-conductor service start -- npm run dev`, and the conductor runs the command in the WP's
worktree. The WP page shows it with its URL, its log and a **Stop** button.
- Only commands matching `permissions.service_commands` are accepted, and shell operators are refused.
- Only an active agent run can start one.
- Services stop by themselves once the WP is approved.

## Safety rails
- **Review cycles.** After `max_review_cycles` rejections, the WP is moved to `blocked` and flagged
  for you. Unblocking it gives it a fresh budget. With an `escalation`, a stronger agent takes the WP over
  first (see [Escalation after review rejections](#escalation-after-review-rejections)).
- **Check failures.** With a `check_command`, a WP whose check fails `max_check_failures` times in a row is
  moved to `blocked` the same way (see [Test gate before review](#test-gate-before-review)).
- **Stalled agents.** If a run ends with the WP still in the lane it started in, the agent's own
  session is resumed `max_nudges` times. After that, an implementer's WP gets one conductor-run
  `for_review` attempt, and otherwise the WP is flagged. An agent that gives up moves its WP to
  `blocked` with a note, and the conductor flags it.
- **One dispatch at a time per WP.** A WP that is being prepared, or being unblocked, is never
  dispatched twice.
- **External work.** WPs claimed outside the conductor are shown as *external* and left alone.
  **Adopt** hands one to an agent in its existing worktree.
- **One agent per worktree.** WPs that share an execution lane (worktree) never run at the same time.
  `max_parallel` caps concurrent runs for each agent.
- **Health checks.** `claude-strata` and `claude-maya` are only dispatched while their local model
  server (Strata app / Project Maya) has a model loaded.
- **Usage limits.** The claude pill shows the plan's 5-hour and 7-day usage. This comes from the
  `rate_limit_event` lines in Claude's own output, so it needs no credentials and is only as fresh as
  the last claude run. While a window is exhausted, the agent counts as unhealthy and nothing is dispatched.
  A review (or implementation) that ends without a verdict while its agent is out of quota is **held**, not
  flagged: the conductor logs why it is paused and resumes the agent's own session automatically once the
  window resets, instead of waking you or spending the nudge budget on an agent that cannot work yet.
  The same goes for a chat reply, a phase run (specify, plan, mission review, …) and a new mission's
  specify run that the limit cuts off mid-turn: held, then resumed in the same session. A run that ended
  normally, such as an agent stopping to ask you something, still waits for you, limit or not. Antigravity
  and Codex quotas work the same way, and an agent with a `fallback` hands its cut-off work to that agent instead of
  holding it (see [Fallback on usage limit](#fallback-on-usage-limit)).
- **spec-kitty gates.** `agent action implement` refuses until `/spec-kitty.analyze` has written a current
  `analysis-report.md`; the conductor flags the WP with that message.

## State
State lives in `.conductor/`:
- `conductor.db`: runs, autopilot flags, needs-human flags and the activity feed;
- `runs/<id>.jsonl`: each agent's stream-json transcript, or a check run's plain output, shown live on
  `/runs/<id>`;
- `runs/<id>.prompt.md`: the prompt each agent was sent;
- `scratch/<id>/`: each run's scratch folder;
- `reviews/`: feedback from reviews done before the switch to native reviews. Native review feedback
  lives in spec-kitty's own `tasks/<WP>/review-feedback-N.md` and `review-cycle-N.md`.

## Layout
| File | Role |
|---|---|
| `conductor/kitty.py` | spec-kitty CLI adapter (JSON envelopes, typed errors) |
| `conductor/frameworks/` | the framework layer: detection, each framework's pipeline, and the spec-kitty and OpenSpec backends |
| `conductor/wp_cli.py` | `kitty-conductor wp`, how agents hand OpenSpec work packages on |
| `conductor/scheduler.py` | `decide()`, a pure decision table, plus the async loop that executes its actions |
| `conductor/agents.py` | Claude Code / local-model / Antigravity / Codex adapter argv, per-role sandbox, system notes, transcript rendering |
| `conductor/usage.py` | Claude plan usage limits from `rate_limit_event` lines, Antigravity quotas from `agy usage --json`, Codex limits from its app server |
| `conductor/runner.py` | process groups, logs, timeouts, reaping |
| `conductor/web/` | FastAPI pages and partials, live updates over SSE, vanilla JS (no build step) |