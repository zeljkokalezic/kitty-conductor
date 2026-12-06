# Kitty Conductor

A thin orchestrator and dashboard for [spec-kitty](https://github.com/spec-kitty/spec-kitty) missions.
It watches every work package (WP) and dispatches headless agents: implementation goes to one agent,
review to another, and rework comes back. It stops when every WP is approved; you run
`spec-kitty accept` / `merge` yourself.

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

## Talking to an agent
Some stops need a person: a playtest, a benchmark on real hardware, a judgment call. The message box on
the WP detail page (or **Reply to agent →** on a flagged card) sends your text to that WP's agent by
**resuming its own session**, so it keeps its full context.
- A message to a busy agent is queued and delivered when its current run ends.
- A blocked WP is reopened (`blocked → in_progress`) when you message its implementer, so the agent can
  hand it on once you say you're done.
- When the agent replies without handing the WP on, the conductor doesn't nudge it. The WP is flagged
  *waiting for you* until you answer.
- Your messages are also written to the WP's Activity Log.

**Services.** A headless agent can't keep a process alive. So for a dev server, preview or benchmark, it
runs `kitty-conductor service start -- npm run dev`, and the conductor runs the command in the WP's
worktree. The WP page shows it with its URL, its log and a **Stop** button.
- Only commands matching `permissions.service_commands` are accepted, and shell operators are refused.
- Only an active agent run can start one.
- Services stop by themselves once the WP is approved.

## Safety rails
- **Review cycles.** After `max_review_cycles` rejections, the WP is moved to `blocked` and flagged
  for you. Unblocking it gives it a fresh budget.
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
- **Health checks.** `claude-strata` is only dispatched while the Strata app has a model loaded.
- **Usage limits.** The claude pill shows the plan's 5-hour and 7-day usage. This comes from the
  `rate_limit_event` lines in Claude's own output, so it needs no credentials and is only as fresh as
  the last claude run. While a window is exhausted, the agent counts as unhealthy and nothing is dispatched.
- **spec-kitty gates.** `agent action implement` refuses until `/spec-kitty.analyze` has written a current
  `analysis-report.md`; the conductor flags the WP with that message.

## Run
```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/kitty-conductor serve --config conductor.yaml   # http://127.0.0.1:9300
.venv/bin/pytest -q
```

Configure projects, agents, routing, limits, tool allowlists and the policy in `conductor.yaml`.
Routing and limits can also be edited from `/settings`. Per-mission autopilot is off by default;
toggle it on the overview or the mission board.

State lives in `.conductor/`:
- `conductor.db`: runs, autopilot flags, needs-human flags and the activity feed;
- `runs/<id>.jsonl`: each agent's stream-json transcript, shown live on `/runs/<id>`;
- `runs/<id>.prompt.md`: the prompt each agent was sent;
- `scratch/<id>/`: each run's scratch folder;
- `reviews/`: feedback from reviews done before the switch to native reviews. Native review feedback
  lives in spec-kitty's own `tasks/<WP>/review-feedback-N.md` and `review-cycle-N.md`.

## Layout
| File | Role |
|---|---|
| `conductor/kitty.py` | spec-kitty CLI adapter (JSON envelopes, typed errors) |
| `conductor/scheduler.py` | `decide()`, a pure decision table, plus the async loop that executes its actions |
| `conductor/agents.py` | Claude Code / claude-strata argv, per-role sandbox, system notes, transcript rendering |
| `conductor/usage.py` | Claude plan usage limits from `rate_limit_event` lines |
| `conductor/runner.py` | process groups, logs, timeouts, reaping |
| `conductor/web/` | FastAPI pages and partials, live updates over SSE, vanilla JS (no build step) |
