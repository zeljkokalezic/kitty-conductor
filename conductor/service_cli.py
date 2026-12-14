"""`kitty-conductor service ...`: what an agent runs to start a dev server it can't keep alive itself.

It talks to the conductor that launched the agent (KITTY_CONDUCTOR_URL, KITTY_CONDUCTOR_RUN are set in
every agent run's environment)."""

from __future__ import annotations

import os
import shlex
import sys
import time

import httpx


def _api(method: str, path: str, timeout: float = 30, **kw) -> dict:
    base = os.environ.get("KITTY_CONDUCTOR_URL")
    if not base or not os.environ.get("KITTY_CONDUCTOR_RUN"):
        sys.exit("kitty-conductor service and wp only work inside a Kitty Conductor agent run.")
    try:
        r = httpx.request(method, base.rstrip("/") + path, timeout=timeout,
                          headers={"X-Conductor-Run": os.environ["KITTY_CONDUCTOR_RUN"]}, **kw)
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        sys.exit(f"conductor unreachable: {e}")
    if not data.get("ok"):
        sys.exit(f"refused: {data.get('error')}")
    return data


def _show(svc: dict, log: str = "") -> None:
    print(f"service {svc['id']} [{svc['status']}] pid {svc.get('pid')}: {svc['cmd']}  (cwd {svc['cwd']})")
    if svc.get("url"):
        print(f"url: {svc['url']}")
    if log:
        print("--- log (tail) ---\n" + log)


def run(args) -> int:
    if args.action == "start":
        cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not cmd:
            sys.exit("usage: kitty-conductor service start [--name N] -- <command>")
        d = _api("POST", "/api/services/start", json={"cmd": shlex.join(cmd), "cwd": os.getcwd(), "name": args.name})
        sid = d["service"]["id"]
        # Give it a moment so the agent sees the URL or an early crash.
        for _ in range(15):
            time.sleep(1)
            d = _api("GET", f"/api/services/{sid}?lines=25")
            if d["service"]["url"] or d["service"]["status"] != "running":
                break
        _show(d["service"], d.get("log", ""))
        print("It keeps running after your session ends; the human sees it on the dashboard and can stop it.")
        return 0
    if args.action == "list":
        for svc in _api("GET", "/api/services")["services"]:
            _show(svc)
        return 0
    if args.action == "stop":
        _show(_api("POST", f"/api/services/{args.id}/stop")["service"])
        return 0
    if args.action == "wait":
        deadline = time.time() + args.timeout
        while time.time() < deadline:
            d = _api("GET", f"/api/services/{args.id}?lines={args.lines}")
            if d["service"]["status"] != "running":
                break
            time.sleep(3)
        _show(d["service"], d.get("log", ""))
        return 0
    d = _api("GET", f"/api/services/{args.id}?lines={args.lines}")  # logs
    _show(d["service"], d.get("log", ""))
    return 0
