#!/usr/bin/env python3
"""Watch a whole lobby build itself: host + master brain (auto) + one Hermes worker.

Creates a throwaway git repo (README.md + gate.py), opens a lobby on it with the master
brain in auto mode, joins one Hermes worker, narrates the board until the brain says done,
and prints what landed on main.

    python3 examples/demo.py             # real: your Hermes model as brain + worker (~1-2 min)
    python3 examples/demo.py --offline   # no model calls: stubbed brain + worker (~10 s)

Needs `hermes` on PATH for the real run (with a model configured, as for any `hermes chat -q`).
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
LOBBY = HERE.parent / "skills" / "lobby-multiplayer" / "scripts" / "lobby.py"

GOAL = ("Write a tiny Python utility library: calc.py with add(a, b) and multiply(a, b), "
        "and a test file test_calc.py with plain asserts that runs with python3. "
        "Keep the repo's gate.py passing.")

GATE = '''import pathlib, runpy

# The gate must be incremental: it passes on the seed, and once a test file exists every
# test_*.py must run clean. (A gate that demanded tests from the start would refuse the
# calc.py task before test_calc.py could land, and refuse test_calc.py before calc.py.)
tests = sorted(pathlib.Path(".").glob("test_*.py"))
if not tests:
    print("gate: no test_*.py yet (nothing to check)")
else:
    for t in tests:
        runpy.run_path(str(t), run_name="__main__")
    print("gate: %d test file(s), ok" % len(tests))
'''

OFFLINE_BRAIN = r'''
import json, pathlib, sys
prompt = sys.stdin.read()
state = pathlib.Path(sys.argv[1])
seen = int(state.read_text()) if state.exists() else 0
if "AUTO MODE" in prompt:
    if seen == 0:
        state.write_text("1")
        print(json.dumps({"ideas": [], "tasks": [{
            "title": "Write calc.py and test_calc.py",
            "spec": "calc.py with add() and multiply(); test_calc.py asserting both",
            "touches": ["calc.py", "test_calc.py"],
            "accept": "python3 gate.py", "deps": []}]}))
    else:
        print(json.dumps({"done": True, "summary": "calc.py and its tests are merged and gate.py passes",
                          "ideas": [], "tasks": []}))
else:
    print(json.dumps({"ideas": [], "tasks": []}))
'''

OFFLINE_WORKER = r'''
import pathlib
pathlib.Path("calc.py").write_text(
    "def add(a, b):\n    return a + b\n\n\ndef multiply(a, b):\n    return a * b\n")
pathlib.Path("test_calc.py").write_text(
    "from calc import add, multiply\n\n"
    "assert add(2, 3) == 5\n"
    "assert multiply(4, 5) == 20\n"
    "assert add(-1, 1) == 0\n"
    "print('test_calc: ok')\n")
print("wrote calc.py and test_calc.py")
'''


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def git(args: list[str], cwd: pathlib.Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)


def http(url: str, method: str = "GET", body=None, token: str | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("X-Lobby-Token", token)
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else None


def wait_state(url: str, secs: float = 25.0) -> None:
    t0 = time.time()
    while time.time() - t0 < secs:
        try:
            http(url + "/api/state")
            return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("the lobby server did not come up")


def main() -> int:
    ap = argparse.ArgumentParser(description="watch a lobby build itself")
    ap.add_argument("--offline", action="store_true", help="no model calls: stubbed brain + worker")
    ap.add_argument("--keep", action="store_true", help="keep the throwaway repo/state dir")
    ap.add_argument("--dir", default="", help="use this directory instead of a temp one")
    ap.add_argument("--timeout", type=int, default=480, help="seconds before giving up (default 480)")
    a = ap.parse_args()

    root = pathlib.Path(a.dir).expanduser().resolve() if a.dir else pathlib.Path(
        tempfile.mkdtemp(prefix="lobby-demo-"))
    root.mkdir(parents=True, exist_ok=True)
    if (root / "origin.git").exists() or (root / "state" / "lobby.db").exists():
        # A reused dir replays the previous run's state DB: /api/state already says done and the
        # demo would print "build complete" in 0 s without building anything.
        print(f"demo: {root} already holds a previous run (origin.git or state/lobby.db) — "
              f"use a fresh --dir or delete it", file=sys.stderr)
        return 2
    origin, server = root / "origin.git", root / "server"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(server)], check=True, capture_output=True)
    (server / "README.md").write_text("# Demo project\n\nA tiny utility library built by the lobby.\n")
    (server / "gate.py").write_text(GATE)
    git(["add", "-A"], server)
    git(["-c", "user.name=seed", "-c", "user.email=seed@demo.local", "commit", "-m", "seed"], server)
    git(["remote", "add", "origin", str(origin)], server)
    git(["push", "-q", "origin", "main"], server)

    port = free_port()
    url = f"http://127.0.0.1:{port}"
    state_dir = root / "state"
    up = [sys.executable, str(LOBBY), "up", "--repo", str(server), "--goal", GOAL,
          "--verify", "python3 gate.py", "--host", "127.0.0.1", "--port", str(port),
          "--state", str(state_dir), "--lease", "180", "--auto", "--auto-rounds", "6",
          "--brain-interval", "4"]
    if a.offline:
        brain = root / "brain_stub.py"
        brain.write_text(OFFLINE_BRAIN)
        up += ["--brain-cmd", f"{sys.executable} {brain} {root / 'brain_seen.txt'}"]
    else:
        up.append("--brain")
    log = open(root / "server.log", "w")
    srv = subprocess.Popen(up, stdout=log, stderr=subprocess.STDOUT)
    worker = None
    t0 = time.time()

    def say(msg: str) -> None:
        print(f"[{time.time() - t0:5.0f}s] {msg}", flush=True)

    try:
        wait_state(url)
        say(f"lobby up at {url}  (repo: {server})")
        token = http(url + "/api/join", "POST", {"name": "demo"})["token"]
        cmd = [sys.executable, str(LOBBY), "work", "--lobby", url, f"--token={token}",
               "--bot", "demo-1", "--dir", str(root / "worker"), "--poll", "2", "--timeout", "300"]
        if a.offline:
            stub = root / "worker_stub.py"
            stub.write_text(OFFLINE_WORKER)
            cmd += ["--exec", f"{sys.executable} {stub}"]
        worker = subprocess.Popen(cmd, stdout=open(root / "worker.log", "w"), stderr=subprocess.STDOUT)
        say("joined as demo, started worker demo-1" + (" (offline stub)" if a.offline else " (your Hermes)"))
        seen: dict[int, str] = {}
        auto_seen = ""
        final = None
        while time.time() - t0 < a.timeout:
            s = http(url + "/api/state")
            for t in s["tasks"]:
                prev = seen.get(t["id"])
                if prev is None:
                    say(f"task #{t['id']} proposed: {t['title']}  [{', '.join(t['touches'])}]")
                if prev != t["state"]:
                    claimer = f" ({t.get('claimant')})" if t.get("claimant") else ""
                    extra = ""
                    if t["state"] in ("open", "blocked") and t.get("last_error"):
                        extra = f" — attempt {t.get('attempts')}: {t['last_error'][:140]}"
                    say(f"task #{t['id']} -> {t['state']}{claimer}{extra}")
                seen[t["id"]] = t["state"]
            st = (s.get("auto") or {}).get("state") or ""
            if st and st != auto_seen:
                auto_seen = st
                say(f"auto: {st}" + (f" — {(s['auto'].get('summary') or '')[:200]}"
                                     if st == "done" else ""))
            if st in ("done", "stalled", "paused"):
                final = s
                break
            time.sleep(2)

        if final is None:
            say("timed out before the lobby said done")
            return 1
        auto = final.get("auto") or {}
        print()
        print("board:")
        for t in final["tasks"]:
            print(f"  #{t['id']:<2} {t['state']:<9} {t['title']}")
        print("\nmerges on main:")
        merges = git(["log", "--merges", "--format=%s", "main"], origin).stdout.strip().splitlines() or ["(none)"]
        print("  " + "\n  ".join(merges))
        print("\nfiles on main:")
        tree = git(["ls-tree", "-r", "--name-only", "main"], origin).stdout.split()
        print("  " + "\n  ".join(tree))
        gate = subprocess.run([sys.executable, "gate.py"], cwd=str(server), capture_output=True, text=True)
        print(f"\ngate.py on the host checkout: exit {gate.returncode}: {(gate.stdout + gate.stderr).strip()}")
        ok = auto.get("state") == "done" and gate.returncode == 0
        say("build complete — done was accepted only after gate.py passed" if ok
            else f"auto ended as {auto.get('state')} (not done)")
        return 0 if ok else 1
    finally:
        if worker is not None and worker.poll() is None:
            worker.terminate()
        if srv.poll() is None:
            srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()
        log.close()
        if a.keep or a.dir:
            print(f"\nkept: {root}")
        else:
            import shutil
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
