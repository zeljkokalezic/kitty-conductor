"""`kitty-conductor wp submit|approve|reject|block`: how an agent hands an OpenSpec work package on.

OpenSpec has no lanes of its own, so the conductor keeps them; an agent moves its own work package by asking the
conductor that launched it (KITTY_CONDUCTOR_URL, KITTY_CONDUCTOR_RUN are set in every agent run's environment).
The run decides which work package it is, and its role what it may do: implementers submit, reviewers approve or
reject, either may block. The conductor checks each move (ticked tasks, a clean worktree, new commits, a feedback
file) and prints why it refused one."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .service_cli import _api


# The conductor applies a move under its write lock, which a dispatch can hold while git and openspec run:
# wait long enough that a slow moment isn't reported as "unreachable" after the move went through.
WP_TIMEOUT = 300


def run(args) -> int:
    body: dict = {"note": getattr(args, "note", None) or ""}
    if args.action == "reject":
        body["feedback_file"] = str(Path(args.feedback_file).expanduser().absolute())
    if args.action == "block":
        body["reason"] = args.reason
    if not os.environ.get("KITTY_CONDUCTOR_RUN"):
        sys.exit("kitty-conductor wp only works inside a Kitty Conductor agent run.")
    result = _api("POST", f"/api/wp/{args.action}", json=body, timeout=WP_TIMEOUT).get("result") or {}
    lane = result.get("lane", "?")
    print(f"{args.action}: done, the work package is now {lane}.")
    if result.get("feedback"):
        print(f"feedback recorded as {result['feedback']}")
    return 0


def add_parser(sub) -> None:
    w = sub.add_parser("wp", help="hand the current OpenSpec work package on (used by agents inside a run)")
    ws = w.add_subparsers(dest="action", required=True)
    x = ws.add_parser("submit", help="implementation done: tasks ticked and committed → for review")
    x.add_argument("--note", default="")
    x = ws.add_parser("approve", help="review: approve the work package")
    x.add_argument("--note", default="")
    x = ws.add_parser("reject", help="review: changes requested, with the feedback file you wrote")
    x.add_argument("--feedback-file", required=True)
    x.add_argument("--note", default="")
    x = ws.add_parser("block", help="you cannot proceed: say why")
    x.add_argument("--reason", required=True)
