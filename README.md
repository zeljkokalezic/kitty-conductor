# Kitty Conductor

A thin orchestrator and dashboard for [spec-kitty](https://github.com/spec-kitty/spec-kitty) missions.
It watches every work package (WP) and dispatches headless agents: implementation goes to one agent,
review to another, and rework comes back. It stops when every WP is approved; you run
`spec-kitty accept` / `merge` yourself.

It follows spec-kitty's *Build a Custom Orchestrator* guide
(`docs/guides/how-to/collaboration/build-custom-orchestrator.md`):

- **spec-kitty owns all state.** Lanes are read with `orchestrator-api mission-state`, and every lane
  change goes through `orchestrator-api` (`start-implementation`, `transition`, `start-review`) with
  `--actor` and `--policy`. Nothing under `kitty-specs/` is ever written by the conductor.
- **Agents never move lanes.** They do the work and end with a tag:
  - the implementer: `<status>done</status>`, or `<status>blocked</status><reason>…</reason>`;
  - the reviewer: `<verdict>approved|changes_requested</verdict><feedback>…</feedback>`.

  The conductor records the outcome:
  - `for_review` with `--subtasks-complete --implementation-evidence-present` (spec-kitty's commit gate applies);
  - `approved`, or `in_progress` for rework, with `--review-result-json`.
- **One host-CLI call.** In spec-kitty 3.2.7, the `for_review` gate ignores `--subtasks-complete`. It works out
  completion from `mark-status` events instead, and orchestrator-api has no subtask command. So after
  `<status>done</status>` the conductor runs `spec-kitty agent tasks mark-status <WP's subtasks> --status done`
  and then the `for_review` transition. The end-to-end test found this.
- **No bypass flags.** Agents run with `--permission-mode acceptEdits` and explicit tool allowlists.
  The reviewer cannot use Edit or Write.

```
planned ──start-implementation──▶ in_progress ──implementer <status>done</status>──▶ for_review
for_review ──start-review──▶ in_review ──<verdict>──▶ approved
                                             └──changes_requested──▶ in_progress (rework run, with feedback)
```

## Safety rails
- **Review cycles.** After `max_review_cycles` rejections, the WP is moved to `blocked` and flagged
  for you. Unblocking it gives it a fresh budget.
- **Stalled agents.** If an agent ends without a usable tag, or spec-kitty rejects `for_review`
  (for example, nothing was committed), its own session is resumed `max_nudges` times with the
  problem. After that the WP is flagged.
- **External work.** WPs claimed outside the conductor are shown as *external* and left alone.
  **Adopt** hands one to an agent in its existing worktree.
- **One agent per worktree.** WPs that share an execution lane (worktree) never run at the same time.
  `max_parallel` caps concurrent runs for each agent.
- **Health checks.** `claude-strata` is only dispatched while the Strata app has a model loaded.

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
- `reviews/`: reviewer feedback, which is referenced from spec-kitty's `review_result.feedback_path`.

## Layout
| File | Role |
|---|---|
| `conductor/kitty.py` | spec-kitty CLI adapter (JSON envelopes, typed errors) |
| `conductor/scheduler.py` | `decide()`, a pure decision table, plus the async loop that executes its actions |
| `conductor/agents.py` | Claude Code / claude-strata argv, prompts, outcome-tag parsing, transcript rendering |
| `conductor/runner.py` | process groups, logs, timeouts, reaping |
| `conductor/web/` | FastAPI pages and partials, live updates over SSE, vanilla JS (no build step) |
