# Kitty Conductor roadmap

Proposals for the next iterations, ordered by how far each moves us toward a fully autonomous
implementation process. Each comes from something seen while building or testing v0.1.

**Suggested next iteration:** 5 (2 and 3 are done). It is cheap and makes long unattended runs much more likely
to finish without help. Item 1 is the largest step toward full autonomy and is worth its own iteration.

## Tier 1: close the autonomy gaps

1. **Design phase from a one-line brief.** Drive `specify → plan → tasks → finalize-tasks` through
   `orchestrator-api specify|plan|tasks`. spec-kitty's decision points (`open-decision` /
   `answer-decision`) appear as dashboard cards you answer with one click. This is the biggest
   missing piece: today a person still writes each mission's spec and tasks.
2. ~~**Escalation instead of blocking.**~~ Done (2026-12-14), see below.
3. ~~**Conductor-run test gate before review.**~~ Done (2026-12-14), see below.
4. **One-click accept and merge.** A "Ready to land" panel runs `orchestrator-api accept-mission` and
   `spec-kitty merge --dry-run`, shows the result, and runs the real merge after you approve. Keep the
   guide's rule: never reset, rebase or force-push `main` to clear `TARGET_BRANCH_NOT_SYNCHRONIZED`.

## Tier 2: trust and visibility

5. **Notifications** (desktop and/or phone push) when a WP needs a human, a mission is ready to
   accept, or Strata unloads its model.
6. **Review view.** The diff, the reviewer's feedback for each cycle, and the test output side by
   side on the WP card, instead of digging through transcripts.
7. **Safer Adopt.** Use spec-kitty's `shell_pid` and the time of the last event to detect a session
   still active in a worktree, and disable Adopt while one is.
8. **Per-agent stats:** first-pass approval rate, rework cycles, time per WP and cost (claude only).
   Shows which kinds of WP claude-strata handles well and where routing should change.

## Tier 3: robustness and reach

9. **Restart recovery.** Re-attach to agent sessions still running from before a conductor restart
   (by pid and session id) instead of marking them `lost`.
10. **spec-kitty governance records.** Pass the WP's `agent_profile` (`--profile`) and record runs as
    spec-kitty invocations (`kitty-ops/`), so the audit trail also lives inside spec-kitty.
11. **Second reviewer family.** Add a Codex or Gemini adapter. The collaboration guides pair
    implementers and reviewers from different model families; today both run on Claude Code.
12. **Run as a service.** A systemd user service, multi-project setup, and a token on the dashboard
    if it is ever exposed beyond localhost.

## Found while switching to native commands

- **Run `/spec-kitty.analyze` automatically.** `agent action implement` refuses until a current
  `analysis-report.md` exists. The conductor could dispatch an analyze run when it sees
  `analysis_report_required`, instead of flagging the WP.
- **Tighter spec-kitty allowlists.** Claude Code's glob rules also match text inside a quoted `--note`, so
  role scoping of `move-task` is best effort. The outcome check catches self-approval. A small wrapper
  command (`kc-handoff for_review|approve|reject`) would make it exact.

## Upstream

- **coord topology: the lane guards contradict each other (3.2.7).** A lane cut from the coordination branch
  carries `kitty-specs/` commits, so `move-task --to for_review` refuses with "kitty-specs/ changes are not allowed
  on lane branches". After its own printed fix (`git restore --source <planning> -- kitty-specs/`),
  `agent action review` refuses with `LANE_AUTO_REBASE_FAILED: R-STATUS-EVENTS-JSONL-UNION` because the lane deleted
  coordination-owned status files. The conductor's specify phase creates missions with `--topology lanes`.

- **File a spec-kitty issue.** `docs/guides/how-to/collaboration/build-custom-orchestrator.md` passes
  `--subtasks-complete` on the `for_review` transition. In 3.2.7 the flag is overwritten by completion
  inferred from `mark-status` events (`coordination/status_transition.py`), so following the guide
  alone leaves every WP stuck in `in_progress`.

## Done

- **Escalation after review rejections** (2026-12-14), Tier 1 item 2:
  - an implementer's (or a project's) `escalation: {to, after}` in conductor.yaml hands a WP rejected `after` times
    to a stronger agent, with every earlier review cycle, before `max_review_cycles` blocks it; spec-kitty and
    OpenSpec alike, and nothing changes without one;
  - review rejections only: failed checks of the test gate don't count;
  - the escalated WP is reviewed by another agent when the escalation agent is also the reviewer
    (`escalation.reviewer` or the reviewer's fallback chain; config load refuses neither);
  - an escalation agent out of quota hands over to its own fallback (never back to the implementer), else the WP
    is blocked (`when_limited: block`, the default) or waits for quota (`when_limited: wait`).

- **Test gate before review** (2026-12-14), Tier 1 item 3:
  - a per-project `check_command` (with `check_timeout_min` and `max_check_failures`) runs in the WP's worktree
    after every hand-off to `for_review` and before any reviewer starts, as a `check` run shown live like an
    agent's;
  - a failure resumes the implementer's own session with the output while the WP stays `for_review`, so no
    review cycle is spent; the check runs again after the fix, and too many failures in a row block the WP;
  - spec-kitty and OpenSpec projects alike; without a `check_command` nothing changes.

- **Usage-limit hold** (2026-12-07):
  - a review (or implementation) that ends without a verdict while its agent is out of Claude plan quota is
    held instead of flagged; the conductor logs the pause and resumes the agent's own session when the window
    resets, so a limit-death no longer wakes you or burns the nudge budget.
  - extended to chat replies, phase runs and draft specify runs, but only those the limit itself cut off
    (the run's `api_error: usage_limit_reached`), so a question the agent asked is never auto-answered.

- **v0.1** (2026-12-06):
  - the WP loop on orchestrator-api: implement, review, rework, block, nudge and adopt;
  - a dashboard with per-mission autopilot;
  - end-to-end test on a scratch mission.
- **v0.3** (2026-12-06):
  - the whole lifecycle from a brief: specify, plan, tasks, analyze, build, accept, merge, mission review,
    retrospective;
  - gates and question cards, and the phase pages;
  - draft missions;
  - verified end to end on a scratch project;
  - closes Tier 1 items 1 and 4.
- **v0.2** (2026-12-06):
  - agents run spec-kitty's native implement and review flow, with fix-mode prompts, checklists,
    baselines and native verdicts;
  - the conductor reads outcomes from lanes;
  - a blocking-only review policy;
  - per-role sandbox and scratch folders;
  - an Activity Log line per hand-off;
  - Claude usage limits on the agent pill;
  - double-dispatch guard.
- **v0.1.1:**
  - live updates on every page, including the health pills and run details;
  - a live/reconnecting indicator;
  - a polling fallback and a refresh when the tab becomes visible again.
