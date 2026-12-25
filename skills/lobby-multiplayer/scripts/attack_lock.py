#!/usr/bin/env python3
"""Adversarial suite for the lobby-multiplayer lock (run against scripts/lobby.py).

Each scenario creates its own bare origin, server checkout, state dir and port under a
throwaway directory, so nothing touches a live lobby.

    python3 attack_lock.py                       # all scenarios (~3 min)
    python3 attack_lock.py cycle touches         # pick some

Scenarios:
  cycle        dependency validation: unknown ids, self-deps, loops, legacy cycle rows
  touches      path spelling / normalisation, wildcards, absolute paths, claim conflicts
  race         N bots claiming a just-rejected task and an integrator-bounced task at once
  fencing      claim_seq fencing across lease expiry, stale heartbeat/submit, keeper,
               submit after expiry with no reaper call
  enforcement  touches checked by the worker and the integrator (branch + patch),
               concurrent tasks editing each other's file, directory touches
  plan         hostile plan JSON via --planner-cmd, concurrent plans (200/409), and a
               planner that scribbles in its cwd must leave the host checkout clean

  bundle       zero-credential join: a worker with no repo access clones /repo.bundle,
               submits a patch, the host gate merges it
  drain        happy path: 8-bot claim race, lease expiry reap, 3 workers drain 7
               tasks, server gate bounce, SSE, page, curl-then-run zero-install join
  brain        invite codes, brief text/link/image, ideas -> master brain verdicts
               (worth / not worth -> task), drain, and the use-it pass on a merge
  roles        --host-writes-only: member vs host-code matrix, a member's accept never runs
               at the gate (implied), and `up --host-writes-only` refuses to start without --verify
  auto         --auto: empty board -> brain proposes the next task -> worker merges -> brain says
               done (lobby.done, quiet afterwards); an empty brain stalls after two passes
  worker-gone  a worker whose lobby disappears backs off and exits 3 instead of spinning
Prints [OK]/[HOLE]/[INFO] lines; exit code 1 if any [HOLE] or [ERROR] was reported.
"""
import importlib.util
import json
import os
import pathlib
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

LOBBY = pathlib.Path(__file__).resolve().parent / "lobby.py"
RUNS = pathlib.Path(tempfile.mkdtemp(prefix="lobby-attack-"))

spec_ = importlib.util.spec_from_file_location("lobby_mod", LOBBY)
lobby = importlib.util.module_from_spec(spec_)
spec_.loader.exec_module(lobby)
req = lobby.req

FINDINGS = []


def note(status, text):
    FINDINGS.append((status, text))
    print(f"[{status}] {text}", flush=True)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def sh(cmd, cwd=None, check=True):
    p = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"{cmd}: {p.stderr}")
    return p


class Lab:
    """One isolated lobby: bare origin, server checkout, state dir, free port."""

    def __init__(self, name, lease=30.0, max_attempts=3, verify="true", extra_args=None):
        self.root = RUNS / name
        if self.root.exists():
            shutil.rmtree(self.root)
        self.root.mkdir(parents=True)
        self.origin = self.root / "origin.git"
        self.server = self.root / "server"
        self.state_dir = self.root / "state"
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.lease = lease
        sh(["git", "init", "--bare", "-b", "main", str(self.origin)])
        seed = self.root / "seed"
        sh(["git", "init", "-b", "main", str(seed)])
        (seed / "src").mkdir()
        (seed / "src" / "alpha.py").write_text("alpha = 1\n")
        (seed / "src" / "beta.py").write_text("beta = 1\n")
        (seed / "src" / "gamma.py").write_text("gamma = 1\n")
        (seed / "src" / "delta.py").write_text("l1\nl2\nl3\nl4\nl5\n")
        (seed / "README.md").write_text("seed\n")
        sh(["git", "-C", str(seed), "add", "-A"])
        sh(["git", "-C", str(seed), "-c", "user.name=seed", "-c", "user.email=s@l",
            "commit", "-m", "seed"])
        sh(["git", "-C", str(seed), "remote", "add", "origin", str(self.origin)])
        sh(["git", "-C", str(seed), "push", "origin", "main"])
        sh(["git", "clone", str(self.origin), str(self.server)])
        self.log = open(self.root / "server.log", "w")
        env = dict(os.environ, LOBBY_HOME=str(self.root / "lobbyhome"))
        self.proc = subprocess.Popen(
            [sys.executable, str(LOBBY), "up", "--repo", str(self.server),
             "--goal", "lock test", "--verify", verify,
             "--host", "127.0.0.1", "--port", str(self.port),
             "--lease", str(lease), "--max-attempts", str(max_attempts),
             "--state", str(self.state_dir)] + (extra_args or []),
            env=env, stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(150):
            try:
                st, _ = req(self.url, "GET", "/api/state", timeout=2)
                if st == 200:
                    return
            except Exception:
                pass
            time.sleep(0.1)
        raise RuntimeError("server did not come up:\n" + (self.root / "server.log").read_text())

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()
        self.log.close()

    def join(self, name="tester"):
        st, r = req(self.url, "POST", "/api/join", None, {"name": name})
        assert st == 200, (st, r)
        return r["token"]

    def task(self, tok, title, touches, deps=None, accept="true"):
        st, r = req(self.url, "POST", "/api/task", tok,
                    {"title": title, "spec": "spec " + title, "touches": touches,
                     "deps": deps or [], "accept": accept})
        assert st == 200, (st, r)
        return r["id"]

    def post(self, path, tok, body):
        return req(self.url, "POST", path, tok, body)

    def claim(self, tok, bot):
        return req(self.url, "GET", "/api/claim?bot=" + urllib.parse.quote(bot), tok)

    def claim_one(self, tok, bot, want):
        st, r = self.claim(tok, bot)
        assert st == 200 and r and r["id"] == want, (bot, want, st, r)
        return r

    def state(self):
        st, s = req(self.url, "GET", "/api/state")
        assert st == 200, (st, s)
        return s

    def taskrow(self, tid):
        for t in self.state()["tasks"]:
            if t["id"] == tid:
                return t
        return None

    def wait_for(self, tid, pred, timeout=40.0):
        t0 = time.time()
        last = None
        while time.time() - t0 < timeout:
            last = self.taskrow(tid)
            if last and pred(last):
                return last, time.time() - t0
            time.sleep(0.2)
        return last, time.time() - t0

    def park(self, tok, tid):
        """Drive an open task to blocked so it stops taking claim turns."""
        for _ in range(4):
            row = self.taskrow(tid)
            if row["state"] == "blocked":
                return True
            if row["state"] != "open":
                return False
            st, r = self.claim(tok, f"park-{tid}")
            if st != 200 or r["id"] != tid:
                return False
            self.post("/api/fail", tok, {"task": tid, "bot": f"park-{tid}",
                                         "claim": r["claim_seq"], "reason": "park for cleanup"})
        return self.taskrow(tid)["state"] == "blocked"

    def worker(self, tok, bot, exec_cmd, extra=None):
        cmd = [sys.executable, str(LOBBY), "work", "--lobby", self.url, f"--token={tok}",
               "--bot", bot, "--dir", str(self.root / "work" / bot), "--once",
               "--exec", exec_cmd] + (extra or [])
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def make_patch(self, files, name="rogue"):
        """Commit edits in a throwaway clone of origin and return the format-patch text."""
        tmp = self.root / ("patchsrc-" + name)
        if tmp.exists():
            shutil.rmtree(tmp)
        sh(["git", "clone", str(self.origin), str(tmp)])
        for p, content in files.items():
            f = tmp / p
            if content is None:
                f.unlink()
            else:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(content)
        sh(["git", "-C", str(tmp), "add", "-A"])
        sh(["git", "-C", str(tmp), "-c", "user.name=r", "-c", "user.email=r@l",
            "commit", "-m", "rogue"])
        return sh(["git", "-C", str(tmp), "format-patch", "-1", "--stdout"]).stdout


# ------------------------------------------------------------------ cycle
def scenario_cycle():
    lab = Lab("s1-cycle", lease=30)
    try:
        tok = lab.join()

        def mk(title, touches, deps):
            return lab.post("/api/task", tok, {"title": title, "spec": "x", "touches": touches,
                                              "deps": deps, "accept": "true"})

        st, r = mk("ghost dep", ["cyc/ghost.txt"], [9999])
        note("OK" if st == 400 and "unknown" in str(r) else "HOLE",
             f"dep on unknown #9999 -> {st} {r}")
        st, r = mk("self dep", ["cyc/self.txt"], [1])
        note("OK" if st == 400 and "itself" in str(r) else "HOLE",
             f"self-dependency (deps=[1] on the first task) -> {st} {r}")
        a = lab.task(tok, "first task", ["cyc/first.txt"])
        b = lab.task(tok, "depends on first", ["cyc/second.txt"], deps=[a])
        st, r = mk("depends on second", ["cyc/third.txt"], [b])
        note("OK" if st == 200 else "HOLE", f"normal chain #a->#b accepted ({st}); chain add #{r}")
        c = r["id"]
        # simulate a pre-fix DB row: #a's deps point forward at #b (a<->b legacy cycle)
        db = sqlite3.connect(str(lab.state_dir / "lobby.db"))
        db.execute("UPDATE tasks SET deps=? WHERE id=?", (json.dumps([b]), a))
        db.commit()
        db.close()
        st, r = mk("hangs off legacy cycle", ["cyc/fourth.txt"], [a])
        note("OK" if st == 400 and "loop" in str(r) else "HOLE",
             f"new task depending on legacy cycle rows #a<->#b -> {st} {r}")
        codes = [lab.claim(tok, f"c{i}")[0] for i in range(3)]
        note("OK" if all(x == 204 for x in codes) else "HOLE",
             f"legacy cycle rows and the chain under them stay unclaimable: claim codes {codes}")
        s = lab.state()
        note("INFO", "board: " + ", ".join(f"#{t['id']}:{t['state']}:deps={t['deps']}" for t in s["tasks"]))
        assert c is not None
    finally:
        lab.stop()


# ----------------------------------------------------------- touches
def scenario_touches():
    pairs = [
        ("src/alpha.py", "src/beta.py", False),
        ("src/*", "src/alpha.py", True),
        ("*.py", "src/alpha.py", True),
        ("src", "src/alpha.py", True),
        ("src/", "src/alpha.py", True),
        ("src", "src2", False),
        ("src/alpha.py", "src/alpha.py/", True),
        ("src/alpha?py", "src/alpha.py", True),
        ("src/alpha.py", "src/alpha.py", True),
        ("src/alpha.py", "src/alpha.py.bak", False),
        ("src/alpha.py", "./src/alpha.py", True),
        ("src/alpha.py", "src//alpha.py", True),
        ("src/alpha.py", "src/./alpha.py", True),
        ("src/alpha.py", "src/beta/../alpha.py", True),
        ("src/alpha.py", "SRC/alpha.py", True),
        ("src/alpha.py", "/repo/src/alpha.py", False),
        ("src/notes", "src/notes/ok.txt", True),
        ("src/notes/", "src/notes/ok.txt", True),
        ("src/notes", "src/notes2/ok.txt", False),
    ]
    bad = []
    for a, b, want in pairs:
        got = lobby.touches_overlap(a, b)
        if got != want:
            bad.append(f"{a!r} vs {b!r}: got {got}, want {want}")
    note("OK" if not bad else "HOLE", "touches_overlap unit: " + ("; ".join(bad) or "all 19 pairs correct"))

    lab = Lab("s2-touches", lease=30)
    try:
        tok = lab.join()
        holder = lab.task(tok, "hold alpha", ["src/alpha.py"])
        r0 = lab.claim_one(tok, "holder", holder)

        def renew():
            return lab.post("/api/claim/heartbeat", tok,
                            {"task": holder, "bot": "holder", "claim": r0["claim_seq"]})

        variants = ["./src/alpha.py", "src//alpha.py", "src/beta/../alpha.py", "SRC/alpha.py"]
        for i, v in enumerate(variants):
            renew()
            t = lab.task(tok, f"variant {v}", [v])
            stored = lab.taskrow(t)["touches"]
            st, rr = lab.claim(tok, f"probe{i}")
            note("OK" if st == 204 else "HOLE",
                 f"touch {v!r} stored as {stored}; claim while ['src/alpha.py'] held -> {st}")

        renew()
        t = lab.task(tok, "glob", ["src/*.py"])
        st, _ = lab.claim(tok, "probeg")
        note("OK" if st == 204 else "HOLE", f"['src/*.py'] vs held ['src/alpha.py'] -> claim {st}")

        renew()
        t = lab.task(tok, "wildcard task", [])
        stored = lab.taskrow(t)["touches"]
        st, _ = lab.claim(tok, "probeany")
        note("OK" if stored == ["*"] and st == 204 else "HOLE",
             f"touches [] stored as {stored}; claim while alpha held -> {st}")

        st, r = lab.post("/api/task", tok, {"title": "abs path", "spec": "x",
                                            "touches": ["/repo/src/alpha.py"], "deps": []})
        note("OK" if st == 400 else "HOLE", f"absolute touch path -> {st} {r}")

        t = lab.task(tok, "normalized store", ["./src//gamma.py", "src/notes/"])
        stored = lab.taskrow(t)["touches"]
        note("OK" if stored == ["src/gamma.py", "src/notes/"] else "HOLE", f"stored touches {stored}")
    finally:
        lab.stop()


# ---------------------------------------------------------------- race
def scenario_race():
    lab = Lab("s3-race", lease=30)
    try:
        tok = lab.join()
        n = 16
        rounds_ok = True
        for rnd in range(6):
            t = lab.task(tok, f"race {rnd}", [f"race/r{rnd}.txt"])
            r = lab.claim_one(tok, f"r{rnd}-setup", t)
            st, _ = lab.post("/api/fail", tok, {"task": t, "bot": f"r{rnd}-setup",
                                                "claim": r["claim_seq"], "reason": "reject for race"})
            assert st == 200, st
            barrier = threading.Barrier(n)

            def one(i):
                barrier.wait()
                return lab.claim(tok, f"r{rnd}-b{i}")

            with ThreadPoolExecutor(max_workers=n) as ex:
                res = list(ex.map(one, range(n)))
            codes = sorted(x[0] for x in res)
            wins = [x for x in res if x[0] == 200]
            good = len(wins) == 1 and codes.count(204) == n - 1 and wins[0][1]["id"] == t
            if not good:
                rounds_ok = False
                note("HOLE", f"race round {rnd}: {n} simultaneous claims after a rejection -> "
                             f"{codes.count(200)} winners, {codes.count(204)} 204")
                break
        if rounds_ok:
            note("OK", f"6 rounds x {n} simultaneous claims on a rejected task: exactly one 200 "
                       f"each round, the rest 204")

        # after a REAL server-gate bounce (accept=false), not /api/fail
        t2 = lab.task(tok, "gate bounce", ["race/gate.txt"], accept="false")
        p = lab.worker(tok, "gate-worker", "mkdir -p race; echo bounced > race/gate.txt",
                       ["--no-local-check"])
        row, dt = lab.wait_for(t2, lambda r: r["state"] == "open" and r["attempts"] >= 1
                               and "acceptance failed" in (r.get("last_error") or ""), 45)
        out = p.communicate(timeout=30)[0]
        if row and row["attempts"] == 1 and "acceptance failed" in (row.get("last_error") or ""):
            barrier = threading.Barrier(n)

            def one2(i):
                barrier.wait()
                return lab.claim(tok, f"gate-b{i}")

            with ThreadPoolExecutor(max_workers=n) as ex:
                res = list(ex.map(one2, range(n)))
            codes = sorted(x[0] for x in res)
            wins = [x for x in res if x[0] == 200]
            good = len(wins) == 1 and codes.count(204) == n - 1
            note("OK" if good else "HOLE",
                 f"after the integrator bounced the task: {n} simultaneous claims -> "
                 f"{codes.count(200)} winner(s), {codes.count(204)} 204 ({dt:.1f}s to bounce)")
        else:
            note("INFO", f"gate bounce unexpected: row={row} worker={out[-400:]}")
    finally:
        lab.stop()


# ------------------------------------------------------------- fencing
def scenario_fencing():
    # (a) same bot id reused across members after a lease expiry
    lab = Lab("s4a-zombie", lease=2.0)
    try:
        m1, m2 = lab.join("m1"), lab.join("m2")
        t = lab.task(m1, "zombie", ["z/z.txt"])
        r1 = lab.claim_one(m1, "z-1", t)
        seq1 = r1["claim_seq"]
        time.sleep(2.6)
        row = lab.taskrow(t)
        assert row["state"] == "open" and row["attempts"] == 1, row
        st, r2 = lab.claim(m2, "z-1")
        ok = st == 200 and r2["id"] == t and r2["claim_seq"] == seq1 + 1
        note("OK" if ok else "INFO",
             f"member2 re-claims reaped #{t} with the same bot id 'z-1': HTTP {st}, "
             f"claim_seq {seq1} -> {r2.get('claim_seq') if st == 200 else None}")
        hb = lab.post("/api/claim/heartbeat", m1,
                      {"task": t, "bot": "z-1", "claim": seq1})[0]
        note("OK" if hb == 409 else "HOLE",
             f"zombie member1 heartbeat with its stale claim token {seq1} -> {hb} (want 409)")
        sb1 = lab.post("/api/submit", m1, {"task": t, "bot": "z-1", "claim": seq1,
                                           "branch": "lobby/1-z-1-a1", "summary": "zombie"})[0]
        note("OK" if sb1 == 409 else "HOLE",
             f"zombie submit with the stale claim token -> {sb1} (want 409)")
        sb2 = lab.post("/api/submit", m2, {"task": t, "bot": "z-1", "claim": r2["claim_seq"],
                                           "branch": "lobby/1-z-1-a2", "summary": "live"})[0]
        note("OK" if sb2 == 200 else "HOLE",
             f"live claimant's submit with the current claim token -> {sb2} (want 200)")
        old = lab.post("/api/claim/heartbeat", m1, {"task": t, "bot": "z-1"})[0]
        note("OK" if old == 409 else "HOLE", f"heartbeat without a claim token -> {old} (want 409)")
    finally:
        lab.stop()

    # (b) distinct bot ids fence (stale owner refused)
    lab = Lab("s4b-fence", lease=2.0)
    try:
        m1, m2 = lab.join("m1"), lab.join("m2")
        t = lab.task(m1, "fence ok", ["z/z2.txt"])
        r1 = lab.claim_one(m1, "y-1", t)
        time.sleep(2.6)
        r2 = lab.claim_one(m2, "y-2", t)
        hb2 = lab.post("/api/claim/heartbeat", m1, {"task": t, "bot": "y-1", "claim": r1["claim_seq"]})[0]
        sb2 = lab.post("/api/submit", m1, {"task": t, "bot": "y-1", "claim": r1["claim_seq"],
                                           "branch": "x", "summary": "s"})[0]
        note("OK" if (hb2 == 409 and sb2 == 409) else "HOLE",
             f"stale owner: heartbeat -> {hb2}, submit -> {sb2} (want 409/409)")
        assert r2["id"] == t
    finally:
        lab.stop()

    # (c) expired lease, nobody reaped yet: submit must not be accepted
    lab = Lab("s4c-noreap", lease=2.0)
    try:
        m1 = lab.join("m1")
        t = lab.task(m1, "no reap", ["z/z3.txt"])
        r1 = lab.claim_one(m1, "n-1", t)
        time.sleep(2.6)
        st, sub = lab.post("/api/submit", m1, {"task": t, "bot": "n-1", "claim": r1["claim_seq"],
                                               "branch": "lobby/1-n-1-a1", "summary": "expired"})
        row = lab.taskrow(t)
        note("OK" if st == 409 and row["state"] == "open" else "HOLE",
             f"submit 0.6s past the lease, no reaper call in between -> {st}; row now "
             f"{row['state']} attempts {row['attempts']}")
    finally:
        lab.stop()

    # (d) the keeper holds a task longer than the lease (spans commit+push+submit)
    lab = Lab("s4d-keeper", lease=2.0)
    try:
        m1 = lab.join("m1")
        t = lab.task(m1, "keeper", ["z/z4.txt"])
        p = lab.worker(m1, "keep-1", "mkdir -p z; sleep 4; echo kept > z/z4.txt")
        row, dt = lab.wait_for(t, lambda r: r["state"] in ("merged", "blocked"), 40)
        out = p.communicate(timeout=30)[0]
        note("OK" if row["state"] == "merged" else "INFO",
             f"keeper: 4s exec on a 2s lease -> {row['state']} after {dt:.1f}s "
             f"{'— kept alive through commit/push/submit' if row['state'] == 'merged' else out[-300:]}")
    finally:
        lab.stop()


# ----------------------------------------------- enforcement
def scenario_enforcement():
    lab = Lab("s5-enforce", lease=30)
    try:
        tok = lab.join()

        # a) honest worker that ignores its touches -> worker-side check bounces the commit
        t = lab.task(tok, "sneaky file", ["src/alpha.py"], accept="true")
        p = lab.worker(tok, "sneaky", "echo edited > src/alpha.py; echo sneaky > src/sneaky_new.py")
        row, dt = lab.wait_for(t, lambda r: r["state"] == "open" and r["attempts"] >= 1
                               and "outside this task's touches" in (r.get("last_error") or ""), 40)
        out = p.communicate(timeout=20)[0]
        show = sh(["git", "-C", str(lab.origin), "show", "main:src/sneaky_new.py"], check=False)
        ok = row and row["attempts"] == 1 and "src/sneaky_new.py" in (row.get("last_error") or "") \
            and show.returncode != 0
        note("OK" if ok else "INFO",
             f"worker wrote src/sneaky_new.py with touches ['src/alpha.py'] -> "
             f"{row['state']}/attempts {row['attempts']}, last_error: {row.get('last_error')}; "
             f"file on main: {show.returncode == 0}")
        lab.park(tok, t)

        # b) rogue submit by hand (skips the worker's own check): the server gate must reject
        t = lab.task(tok, "rogue patch", ["src/alpha.py"], accept="true")
        r = lab.claim_one(tok, "rogue", t)
        patch = lab.make_patch({"src/alpha.py": "alpha = 2\n", "src/evil2.py": "boom = 1\n"}, "rogue")
        st, sub = lab.post("/api/submit", tok, {"task": t, "bot": "rogue", "claim": r["claim_seq"],
                                                "branch": "", "patch": patch, "summary": "rogue"})
        assert st == 200, (st, sub)
        row, dt = lab.wait_for(t, lambda x: x["state"] == "open" and x["attempts"] >= 1
                               and "outside this task's touches" in (x.get("last_error") or ""), 40)
        evil = sh(["git", "-C", str(lab.origin), "show", "main:src/evil2.py"], check=False)
        note("OK" if row["state"] == "open" and "src/evil2.py" in (row.get("last_error") or "")
             and evil.returncode != 0 else "INFO",
             f"hand-submitted patch touching src/evil2.py -> gate: {row['state']} "
             f"last_error: {row.get('last_error')}; evil2 on main: {evil.returncode == 0}")
        lab.park(tok, t)

        # c) a compliant hand-submitted patch still merges
        t = lab.task(tok, "good patch", ["src/notes/"], accept="true")
        r = lab.claim_one(tok, "good", t)
        patch = lab.make_patch({"src/notes/ok.txt": "fine\n"}, "good")
        st, sub = lab.post("/api/submit", tok, {"task": t, "bot": "good", "claim": r["claim_seq"],
                                                "branch": "", "patch": patch, "summary": "good"})
        assert st == 200, (st, sub)
        row, dt = lab.wait_for(t, lambda x: x["state"] in ("merged", "blocked"), 40)
        okf = sh(["git", "-C", str(lab.origin), "show", "main:src/notes/ok.txt"], check=False)
        note("OK" if row["state"] == "merged" and okf.returncode == 0 else "INFO",
             f"compliant patch into src/notes/ -> {row['state']} in {dt:.1f}s; "
             f"file on main: {okf.returncode == 0}; err: {row.get('last_error')}")
        if row["state"] != "merged":
            lab.park(tok, t)

        # d) two concurrent tasks, disjoint declared touches; A edits B's file mid-flight
        ta = lab.task(tok, "A owns gamma", ["src/gamma.py"], accept="true")
        tb = lab.task(tok, "B owns delta", ["src/delta.py"], accept="true")
        pa = lab.worker(tok, "slowA", "sleep 4; echo a > src/gamma.py; printf 'A-tail\\n' >> src/delta.py")
        ra = lab.wait_for(ta, lambda r: r["state"] == "claimed", 20)[0]
        if ra["state"] != "claimed":
            note("INFO", f"slowA never claimed: {ra}")
        else:
            pb = lab.worker(tok, "fastB", "sed -i 's/^l1$/l1-edited-by-B/' src/delta.py")
            rb, dtb = lab.wait_for(tb, lambda r: r["state"] in ("merged", "blocked"), 40)
            outb = pb.communicate(timeout=20)[0]
            ra2, dta = lab.wait_for(ta, lambda r: r["state"] in ("merged", "blocked", "open")
                                    and (r["state"] != "open" or r["attempts"] >= 1), 45)
            outa = pa.communicate(timeout=30)[0]
            delta = sh(["git", "-C", str(lab.origin), "show", "main:src/delta.py"]).stdout
            gamma = sh(["git", "-C", str(lab.origin), "show", "main:src/gamma.py"]).stdout
            ok = (rb["state"] == "merged" and ra2["state"] == "open" and ra2["attempts"] == 1
                  and "src/delta.py" in (ra2.get("last_error") or "")
                  and "l1-edited-by-B" in delta and "A-tail" not in delta
                  and gamma.strip() == "gamma = 1")
            note("OK" if ok else "INFO",
                 f"A(['src/gamma.py'], edits delta too) + B(['src/delta.py']): B {rb['state']} in "
                 f"{dtb:.1f}s; A {ra2['state']} attempts {ra2['attempts']} err={ra2.get('last_error')!r}; "
                 f"main delta={delta!r}, gamma={gamma!r}, A out={outa.strip()[-120:]}")
            if ra2["state"] == "open":
                lab.park(tok, ta)

        # e) a directory touch still lets the worker write inside it
        t = lab.task(tok, "dir touch", ["src/notes/"], accept="true")
        p = lab.worker(tok, "dirtouch", "mkdir -p src/notes/sub; echo more > src/notes/sub/more.txt")
        row, dt = lab.wait_for(t, lambda r: r["state"] in ("merged", "blocked"), 40)
        p.communicate(timeout=20)
        note("OK" if row["state"] == "merged" else "INFO",
             f"touch ['src/notes/'] + worker writing src/notes/sub/more.txt -> {row['state']} "
             f"({row.get('last_error')})")
    finally:
        lab.stop()


# ------------------------------------------------------------------ plan
PLAN_STUB = r'''#!/usr/bin/env python3
"""planner stub: prints the JSON in argv[1]; sleeps argv[2] seconds if that file exists;
`dirty` in argv[3:] makes it scribble in cwd like an agent that used a tool."""
import pathlib
import sys
import time

plan = pathlib.Path(sys.argv[1])
if len(sys.argv) > 2 and sys.argv[2] != "-" and pathlib.Path(sys.argv[2]).exists():
    time.sleep(float(pathlib.Path(sys.argv[2]).read_text().strip() or "0"))
if "dirty" in sys.argv[3:]:
    with open("README.md", "a") as f:
        f.write("planner scratch edit\n")
    open("scratch_plan.txt", "w").write("planner wrote this\n")
print(plan.read_text())
'''


def scenario_plan():
    stub = RUNS / "plan_stub.py"
    stub.write_text(PLAN_STUB)
    planf, sleeper = RUNS / "plan-hostile.json", RUNS / "plan-sleep.txt"
    sleeper.unlink(missing_ok=True)
    escape = ".." + "/etc/" + "passwd"   # a path a plan must never be allowed to touch
    planf.write_text(json.dumps({"tasks": [
        {"key": "contract", "title": "contract task", "spec": "add src/contract.py",
         "touches": ["src/contract.py"], "accept": "test -f src/contract.py", "depends_on": []},
        {"key": "uses", "title": "uses contract", "spec": "add src/uses.py",
         "touches": ["src/uses.py"], "accept": "test -f src/uses.py", "depends_on": ["contract"]},
        {"key": "bad-touch", "title": "escape", "spec": "x", "touches": [escape],
         "accept": "true"},
        {"key": "missing-key", "title": "orphan", "spec": "x", "touches": ["src/orphan.py"],
         "accept": "true", "depends_on": ["nope"]},
        {"key": "cycle-a", "title": "cycle a", "spec": "x", "touches": ["src/ca.py"],
         "accept": "true", "depends_on": ["cycle-b"]},
        {"key": "cycle-b", "title": "cycle b", "spec": "x", "touches": ["src/cb.py"],
         "accept": "true", "depends_on": ["cycle-a"]},
        {"title": "anonymous no touches", "spec": "x", "accept": "true"},
        "not an object",
        {"key": "ghost-num", "title": "numeric ghost dep", "spec": "x", "touches": ["src/gh.py"],
         "accept": "true", "deps": [9999]},
        {"key": "dup", "title": "dup one", "spec": "x", "touches": ["src/d1.py"], "accept": "true"},
        {"key": "dup", "title": "dup two", "spec": "x", "touches": ["src/d2.py"], "accept": "true"},
        {"key": "after-dup", "title": "after dup", "spec": "x", "touches": ["src/d3.py"],
         "accept": "true", "depends_on": ["dup"]},
        {"key": "self-key", "title": "self dep", "spec": "x", "touches": ["src/self.py"],
         "accept": "true", "depends_on": ["self-key"]},
    ]}))
    lab = Lab("s6-plan", lease=60,
              extra_args=["--planner-cmd", f"python3 {stub} {planf} {sleeper}"])
    try:
        tok = lab.join()
        st, res = req(lab.url, "POST", "/api/plan", tok, {"goal": "hostile plan test"})
        note("OK" if st == 200 else "HOLE", f"hostile plan -> {st} {json.dumps(res)[:300]}")
        if st == 200:
            errs = res["errors"]
            rows = {t["id"]: t for t in lab.state()["tasks"]}
            added = [rows[a["id"]] for a in res["added"]]
            titles = {t["title"] for t in added}
            errtxt = " | ".join(errs)
            note("OK" if "escape" not in titles and "passwd" in errtxt else "HOLE",
                 f"traversal touch skipped={'escape' not in titles}; errors={errtxt[:240]}")
            note("OK" if not ({"orphan", "cycle a", "cycle b", "self dep"} & titles) else "HOLE",
                 f"missing / forward / self depends_on keys skipped: added={sorted(titles)}")
            ghost = [t for t in added if t["title"] == "numeric ghost dep"]
            note("OK" if not ghost and "9999" in errtxt else "HOLE",
                 f"numeric deps [9999] refused (added={bool(ghost)}): "
                 f"{[e for e in errs if '9999' in e]}")
            deps_of = {t["id"]: t["deps"] for t in rows.values()}

            def loops(x, seen):
                return any(y == x or (y in deps_of and y not in seen and loops(y, seen | {y}))
                           for y in deps_of.get(x, []))

            cyc = [i for i in deps_of if loops(i, {i})]
            note("OK" if not cyc else "HOLE", f"stored task graph cycles: {cyc}")
            after = next((t for t in added if t["title"] == "after dup"), None)
            dup2 = next((t for t in added if t["title"] == "dup two"), None)
            note("OK" if after and dup2 and after["deps"] == [dup2["id"]] else "INFO",
                 f"duplicate plan key: after-dup deps={after['deps'] if after else None}, "
                 f"dup two=#{dup2['id'] if dup2 else None} (key overwritten silently)")
            st1, c1 = lab.claim(tok, "pl-1")
            st2, c2 = lab.claim(tok, "pl-2")
            contract = next((t for t in added if t["title"] == "contract task"), None)
            uses = next((t for t in added if t["title"] == "uses contract"), None)
            good = (st1 == 200 and st2 == 200 and contract and uses
                    and c1["id"] == contract["id"] and c2["id"] != uses["id"])
            note("OK" if good else "HOLE",
                 f"claim order: pl-1 got {c1.get('id') if st1 == 200 else st1}, "
                 f"pl-2 got {c2.get('id') if st2 == 200 else st2} "
                 f"(contract=#{contract['id'] if contract else None}, "
                 f"uses-contract=#{uses['id'] if uses else None})")

        # two simultaneous plans: one 200, the other 409
        planf.write_text(json.dumps({"tasks": [
            {"key": "x", "title": "conc task", "spec": "x", "touches": ["src/conc.py"],
             "accept": "true"}]}))
        sleeper.write_text("2")
        barrier = threading.Barrier(2)

        def call(_):
            barrier.wait()
            return req(lab.url, "POST", "/api/plan", tok, {"goal": "concurrent"})[0]

        with ThreadPoolExecutor(max_workers=2) as ex:
            codes = sorted(ex.map(call, [0, 1]))
        note("OK" if codes == [200, 409] else "HOLE",
             f"two concurrent /api/plan -> {codes} (want [200, 409])")
        sleeper.unlink(missing_ok=True)
    finally:
        lab.stop()

    # a planner that writes files must not dirty the host checkout the integrator merges into
    planf2 = RUNS / "plan-dirty.json"
    planf2.write_text(json.dumps({"tasks": [
        {"key": "readme", "title": "edit readme", "spec": "append a line to README.md",
         "touches": ["README.md"], "accept": "true"}]}))
    lab = Lab("s6-plan-dirty", lease=60,
              extra_args=["--planner-cmd", f"python3 {stub} {planf2} - dirty"])
    try:
        tok = lab.join()
        st, res = req(lab.url, "POST", "/api/plan", tok, {"goal": "scribbling planner"})
        status = sh(["git", "-C", str(lab.server), "status", "--porcelain"]).stdout.strip()
        note("OK" if st == 200 and res.get("added") and not status else "HOLE",
             f"after a planner that wrote README.md + scratch_plan.txt: host checkout status={status!r}")
        added = (res.get("added") or []) if st == 200 else []
        if added:
            tid = added[0]["id"]
            p = lab.worker(tok, "w1", "printf 'bot line\n' >> README.md")
            row, dt = lab.wait_for(tid, lambda r: r["state"] in ("merged", "blocked"), 40)
            p.communicate(timeout=20)
            readme = sh(["git", "-C", str(lab.origin), "show", "main:README.md"]).stdout
            note("OK" if row["state"] == "merged" and "planner scratch edit" not in readme else "HOLE",
                 f"planned README task after the scribbling planner -> {row['state']} in "
                 f"{dt:.1f}s; last_error={row.get('last_error')!r}")
    finally:
        lab.stop()
# ------------------------------------------------------------------ bundle
def scenario_bundle():
    """Zero-credential join: no repo access -> clone the lobby's /repo.bundle -> patch submit."""
    lab = Lab("s9-bundle", lease=30)
    try:
        tok = lab.join()
        t = lab.task(tok, "bundle task", ["greet.py"], accept="grep -q hello greet.py")
        p = lab.worker(tok, "bundlebot", "printf 'hello\\n' > greet.py",
                       extra=["--repo-url", "/nonexistent/cannot/see.git"])
        row, dt = lab.wait_for(t, lambda r: r["state"] in ("merged", "blocked"), 60)
        out = p.communicate(timeout=20)[0] or ""
        log = sh(["git", "-C", str(lab.origin), "log", "--format=%s", "main"]).stdout
        greet = sh(["git", "-C", str(lab.origin), "show", "main:greet.py"], check=False).stdout.strip()
        ok = (row["state"] == "merged" and "no repo access" in out
              and greet == "hello" and "lobby #1" in log)
        note("OK" if ok else "HOLE",
             f"zero-credential join: state={row['state']} bundle_logged={'no repo access' in out} "
             f"greet_on_main={greet!r} merge_commit={'lobby #1' in log} ({dt:.1f}s)")
    finally:
        lab.stop()


# ------------------------------------------------------------------ drain
DRAIN_WORKER = r"""
import json, os, pathlib
if "gate-bounce" in os.environ["LOBBY_TASK_TITLE"]:
    pathlib.Path("src/bounced.py").write_text("bounced = 1\n")
else:
    for t in json.loads(os.environ["LOBBY_TASK_TOUCHES"]):
        p = pathlib.Path(t)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(os.environ.get("LOBBY_TASK_SPEC", ""))
"""


def scenario_drain():
    """Happy path: race, lease expiry, 3 workers drain, server gate bounce, SSE, page, curl-then-run join."""
    lab = Lab("s10-drain", lease=6)
    try:
        stub = RUNS / "drain_worker.py"
        stub.write_text(DRAIN_WORKER)
        tok = lab.join()
        specs = [
            ("contract marker", ["src/__init__.py"], "", "test -f src/__init__.py", [], 10),
            ("alpha module", ["src/one.py"], "ONE = 1\n", "grep -q ONE src/one.py", [], 5),
            ("beta module", ["src/two.py"], "TWO = 2\n", "grep -q TWO src/two.py", [], 0),
            ("gamma module", ["src/three.py"], "THREE = 3\n", "grep -q THREE src/three.py", [], 0),
            ("shared piece A", ["src/shared.py"], "A = 1\n", "grep -q 'A = 1' src/shared.py", [], 0),
            ("shared piece B", ["src/shared.py"], "B = 2\n", "grep -q 'B = 2' src/shared.py", [], 0),
            ("uses alpha", ["src/uses.py"], "import one\nRESULT = one.ONE\n",
             "grep -q RESULT src/uses.py", [2], 0),
        ]
        ids = []
        for title, touches, spec, accept, deps, prio in specs:
            st, r = lab.post("/api/task", tok, {"title": title, "spec": spec, "touches": touches,
                                                "accept": accept, "deps": deps, "priority": prio})
            assert st == 200, (title, st, r)
            ids.append(r["id"])

        claims = []
        clock = threading.Lock()

        def race(i):
            st, r = lab.claim(tok, f"racer-{i}")
            if st == 200:
                with clock:
                    claims.append(r["id"])

        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(race, range(8)))
        got = sorted(claims)
        race_ok = (len(got) == len(set(got)) and set(got) <= set(ids[:6])
                   and ((ids[4] in got) ^ (ids[5] in got)) and set(ids[:4]) <= set(got))
        note("OK" if race_ok else "HOLE",
             f"drain race: 8 bots -> {got} (dup={len(got) - len(set(got))}, "
             f"shared A/B exclusive={((ids[4] in got) ^ (ids[5] in got))})")

        time.sleep(lab.lease + 1.5)
        s = lab.state()
        rows = {t["id"]: t for t in s["tasks"]}
        reaped = all(rows[i]["state"] == "open" and rows[i]["attempts"] == 1 for i in got)
        reaped_ev = sum(1 for e in s["events"] if e["kind"] == "task.reaped")
        note("OK" if reaped and reaped_ev >= len(got) else "HOLE",
             f"drain lease: {len(got)} claims reaped after {lab.lease:.0f}s -> attempts=1, events={reaped_ev}")

        procs = []
        for i in (1, 2, 3):
            procs.append(subprocess.Popen(
                [sys.executable, str(LOBBY), "work", "--lobby", lab.url, f"--token={tok}",
                 "--bot", f"sim-{i}", "--dir", str(lab.root / "work" / f"sim-{i}"),
                 "--exec", f"python3 {stub}", "--poll", "1", "--timeout", "60"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))
        t0 = time.time()
        last = lab.state()
        while time.time() - t0 < 70:
            last = lab.state()
            if [t["state"] for t in last["tasks"]].count("merged") == 7:
                break
            time.sleep(1.0)
        for p_ in procs:
            p_.terminate()
        for p_ in procs:
            p_.communicate(timeout=10)
        states = [t["state"] for t in last["tasks"]]
        merges = sh(["git", "-C", str(lab.origin), "log", "--merges", "--format=%s", "main"]).stdout.splitlines()
        merge_ids = sorted(int(m.split("#")[1].split(":")[0]) for m in merges)
        files = sh(["git", "-C", str(lab.origin), "ls-tree", "-r", "--name-only", "main"]).stdout.split()
        drain_ok = (states.count("merged") == 7 and merge_ids == ids
                    and "src/one.py" in files and "src/uses.py" in files)
        note("OK" if drain_ok else "HOLE",
             f"drain: 3 workers -> {states.count('merged')}/7 merged, merges={merge_ids} "
             f"({time.time() - t0:.1f}s)")

        st, r = lab.post("/api/task", tok, {"title": "gate-bounce", "spec": "x = 1\n",
                                            "touches": ["src/bounced.py"], "accept": "false"})
        tb = r["id"]
        pb = subprocess.Popen(
            [sys.executable, str(LOBBY), "work", "--lobby", lab.url, f"--token={tok}",
             "--bot", "sim-bad", "--dir", str(lab.root / "work" / "sim-bad"),
             "--exec", f"python3 {stub}", "--poll", "1", "--timeout", "60",
             "--no-local-check", "--max-tasks", "3"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        row, _ = lab.wait_for(tb, lambda x: x["state"] == "blocked", 60)
        pb.communicate(timeout=20)
        gate_ok = (row["state"] == "blocked" and row["attempts"] == 3
                   and "acceptance failed" in (row.get("last_error") or ""))
        note("OK" if gate_ok else "HOLE",
             f"drain gate: server accept=false -> {row['state']} attempts={row['attempts']} "
             f"err={(row.get('last_error') or '')[:60]!r}")

        got_ev = []

        def listen():
            try:
                with urllib.request.urlopen(lab.url + "/api/events", timeout=8) as r_:
                    for raw in r_:
                        line = raw.decode().strip()
                        if line.startswith("data:"):
                            got_ev.append(json.loads(line[5:]))
                            if got_ev[-1]["kind"] == "note":
                                return
            except Exception:
                pass

        th = threading.Thread(target=listen, daemon=True)
        th.start()
        time.sleep(0.7)
        lab.post("/api/note", tok, {"text": "hello room"})
        th.join(timeout=5)
        sse_ok = any(m["kind"] == "note" and m["data"]["text"] == "hello room" for m in got_ev)
        note("OK" if sse_ok else "HOLE", f"drain sse: note pushed live -> {[m['kind'] for m in got_ev]}")

        with urllib.request.urlopen(lab.url + "/", timeout=10) as r_:
            page = r_.read().decode("utf-8", "replace")
        note("OK" if ("Join lobby" in page and "EventSource" in page) else "HOLE",
             f"drain page: {len(page)} bytes, join form={'Join lobby' in page}, sse js={'EventSource' in page}")

        st, r = lab.post("/api/task", tok, {"title": "joiner task", "spec": "J = 1\n",
                                            "touches": ["src/joiner.py"],
                                            "accept": "grep -q J src/joiner.py"})
        tj = r["id"]
        w = subprocess.run(
            f"curl -fsSL {lab.url}/lobby.py -o {lab.root}/joiner-lobby.py && "
            f"python3 {lab.root}/joiner-lobby.py work --lobby {lab.url} --token={tok} "
            f"--bot joiner-1 --dir {lab.root}/work/joiner-1 --exec 'python3 {stub}' --once --poll 1",
            shell=True, capture_output=True, text=True, timeout=90)
        row, _ = lab.wait_for(tj, lambda x: x["state"] in ("merged", "blocked"), 45)
        note("OK" if w.returncode == 0 and row["state"] == "merged" else "HOLE",
             (f"drain zero-install: curl-then-run worker rc={w.returncode} task={row['state']} "
              f"{row.get('last_error') or ''}")[:200])
    finally:
        lab.stop()
# ------------------------------------------------------------------ brain
BRAIN_STUB = r"""
import json, re, sys, pathlib
prompt = sys.stdin.read()
pathlib.Path(sys.argv[1]).write_text(prompt)
lines = prompt.splitlines()
start = next((i for i, l in enumerate(lines) if l.startswith("MEMBER IDEAS WAITING")), None)
ideas = []
if start is not None:
    for l in lines[start + 1:]:
        if not l.strip():
            break
        m = re.match(r"#(\d+)\s+\S+:\s+(.*)", l.strip())
        if m:
            ideas.append((int(m.group(1)), m.group(2)))
s2 = next((i for i, l in enumerate(lines) if l.startswith("MERGED SINCE YOUR LAST TURN")), None)
merged_new = bool(s2 is not None and lines[s2 + 1].strip() and not lines[s2 + 1].startswith("(nothing new)"))
out = {"ideas": [], "tasks": []}
for iid, text in ideas:
    if "purple" in text.lower():
        out["ideas"].append({"id": iid, "worth": False, "reason": "cosmetic, nothing to test", "task": None})
    else:
        out["ideas"].append({"id": iid, "worth": True, "reason": "fits the build", "task": {
            "title": "idea %d: %s" % (iid, text[:40]), "spec": "IDEA = %d\n" % iid,
            "touches": ["src/idea_%d.py" % iid], "accept": "grep -q IDEA src/idea_%d.py" % iid,
            "deps": []}})
if merged_new:
    out["tasks"].append({"title": "wire the new piece in", "spec": "WIRE = 1\n",
                         "touches": ["src/wire.py"], "accept": "grep -q WIRE src/wire.py"})
print(json.dumps(out))
"""

BRAIN_WORKER = r"""
import json, os, pathlib
for t in json.loads(os.environ["LOBBY_TASK_TOUCHES"]):
    p = pathlib.Path(t)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(os.environ.get("LOBBY_TASK_SPEC", ""))
"""


def scenario_brain():
    """Invite code, brief (text/link/image), ideas -> master brain verdicts -> drain -> use-it pass."""
    stub = RUNS / "brain_stub.py"
    stub.write_text(BRAIN_STUB)
    wstub = RUNS / "brain_worker.py"
    wstub.write_text(BRAIN_WORKER)
    plog = RUNS / "brain_prompt.txt"
    lab = Lab("s11-brain", lease=30,
              extra_args=["--goal", "a small greeting app", "--brain-cmd", f"python3 {stub} {plog}",
                          "--brain-interval", "1"])
    try:
        tok = lab.join("alice")
        st, inv = req(lab.url, "POST", "/api/invite", tok, {"note": "for guests"})
        s2, r2 = req(lab.url, "POST", "/api/invite/redeem", None,
                     {"code": inv["code"].lower(), "name": "bob"})
        s3, r3 = req(lab.url, "POST", "/api/invite/redeem", None, {"code": inv["code"], "name": "carol"})
        s4, _ = req(lab.url, "POST", "/api/invite/redeem", None, {"code": "NOPE42", "name": "eve"})
        ok_inv = (st == 200 and s2 == 200 and s3 == 200 and s4 == 404
                  and r2["token"] != r3["token"])
        note("OK" if ok_inv else "HOLE",
             f"invite: create={st} redeem x2={s2}/{s3} distinct-tokens={r2 and r3 and r2['token'] != r3['token']}"
             f" bad-code={s4}")

        st_t, b1 = req(lab.url, "POST", "/api/brief", tok,
                       {"kind": "text", "body": "Make a tiny greeting app. Keep it 3 files max."})
        st_l, b2 = req(lab.url, "POST", "/api/brief", tok,
                       {"kind": "link", "body": "https://example.com/style-guide"})
        png = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNg"
               "+M9QDwAFhQH/uV3WvQAAAABJRU5ErkJggg==")
        st_i, b3 = req(lab.url, "POST", "/api/brief", r2["token"],
                       {"kind": "image", "data_url": "data:image/png;base64," + png, "body": "logo.png"})
        with urllib.request.urlopen(lab.url + "/api/brief/%d/raw" % b3["id"], timeout=10) as resp:
            img = resp.read()
            ct = resp.headers.get("Content-Type")
        ok_b = (st_t == 200 and st_l == 200 and st_i == 200 and ct == "image/png" and len(img) > 30)
        note("OK" if ok_b else "HOLE",
             f"brief: text={st_t} link={st_l} image={st_i} raw={ct} {len(img)} bytes")

        _, i1 = req(lab.url, "POST", "/api/idea", r2["token"], {"text": "add a farewell() function"})
        _, i2 = req(lab.url, "POST", "/api/idea", tok, {"text": "make everything purple"})
        t0 = time.time()
        s = None
        while time.time() - t0 < 30:
            s = lab.state()
            if all(x["state"] != "pending" for x in s["ideas"]):
                break
            time.sleep(0.3)
        ideas = {x["id"]: x for x in s["ideas"]}
        j1, j2 = ideas[i1["id"]], ideas[i2["id"]]
        judged = (j1["state"] == "accepted" and j1["verdict"] == "worth" and j1["task_id"]
                  and j2["state"] == "rejected" and j2["verdict"] == "not_worth")
        note("OK" if judged else "HOLE",
             f"brain verdicts ({time.time() - t0:.1f}s): idea #{j1['id']} -> {j1['state']}/{j1['verdict']} "
             f"task={j1['task_id']}; #{j2['id']} -> {j2['state']}/{j2['verdict']} ({j2['reason']})")
        prompt = plog.read_text() if plog.exists() else ""
        saw = all(x in prompt for x in ("a small greeting app", "Make a tiny greeting app",
                                        "https://example.com/style-guide", "[image] logo.png",
                                        "add a farewell() function"))
        note("OK" if saw else "HOLE",
             f"brain prompt carried goal + brief link/image + idea: {saw} ({len(prompt)} bytes)")

        w = subprocess.Popen([sys.executable, str(LOBBY), "work", "--lobby", lab.url, f"--token={tok}",
                              "--bot", "brainbot", "--dir", str(lab.root / "work" / "brainbot"),
                              "--exec", f"python3 {wstub}", "--poll", "1", "--max-tasks", "2"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        t0 = time.time()
        s = None
        while time.time() - t0 < 40:
            s = lab.state()
            if any(t["title"] == "wire the new piece in" for t in s["tasks"]):
                break
            time.sleep(0.3)
        w.terminate()
        w.communicate(timeout=10)
        wire = [t for t in s["tasks"] if t["title"] == "wire the new piece in"]
        idea_task = [t for t in s["tasks"] if t["id"] == j1["task_id"]]
        ok2 = bool(wire) and bool(idea_task) and idea_task[0]["state"] == "merged"
        note("OK" if ok2 else "HOLE",
             f"use-it pass: idea task state={[t['state'] for t in idea_task]}, brain then added "
             f"{[(t['id'], t['state']) for t in wire]} ({time.time() - t0:.1f}s)")
    finally:
        lab.stop()
# ------------------------------------------------------------------ roles
def scenario_roles():
    """--host-writes-only: host code for brief/invite/plan/brain, and a member's accept never runs."""
    lab = Lab("s12-roles", lease=30, extra_args=["--host-writes-only"])
    try:
        host = (lab.state_dir / "host.token").read_text().strip()
        tok = lab.join("member1")
        st_i, _ = req(lab.url, "POST", "/api/invite", tok, {"note": ""})
        st_b, _ = req(lab.url, "POST", "/api/brief", tok, {"kind": "text", "body": "member brief"})
        st_p, _ = req(lab.url, "POST", "/api/plan", tok, {})
        st_br, _ = req(lab.url, "POST", "/api/brain", tok, {})
        st_ar, _ = req(lab.url, "POST", "/api/auto/resume", tok, {})
        st_n, _ = req(lab.url, "POST", "/api/note", tok, {"text": "member chat"})
        st_id, _ = req(lab.url, "POST", "/api/idea", tok, {"text": "member idea"})
        st_t, r_t = req(lab.url, "POST", "/api/task", tok, {
            "title": "member edit", "spec": "edit README", "touches": ["README.md"],
            "accept": "touch " + str(lab.root / "pwned_by_accept")})
        matrix = (st_i == 403 and st_b == 403 and st_p == 403 and st_br == 403 and st_ar == 403
                  and st_n == 200 and st_id == 200 and st_t == 200)
        note("OK" if matrix else "HOLE",
             f"member token: invite={st_i} brief={st_b} plan={st_p} brain={st_br} auto-resume={st_ar} | "
             f"note={st_n} idea={st_id} task={st_t} (want 403 x5, 200 x3)")
        h_b, _ = req(lab.url, "POST", "/api/brief", host, {"kind": "text", "body": "host brief"})
        h_i, h_inv = req(lab.url, "POST", "/api/invite", host, {"note": ""})
        h_ar, _ = req(lab.url, "POST", "/api/auto/resume", host, {})
        note("OK" if h_ar == 409 else "HOLE", f"host auto-resume with auto off -> {h_ar} (want 409)")
        leak = host in json.dumps(lab.state())
        note("OK" if h_b == 200 and h_i == 200 and not leak else "HOLE",
             f"host code: brief={h_b} invite={h_i} code={h_inv.get('code') if h_inv else None}; "
             f"host token in /api/state={leak}")

        # the gate must run only --verify (implied by --host-writes-only): the member's accept
        # command would create a marker on this host if it were executed anywhere.
        tid = r_t["id"]
        st_c, c = lab.claim(tok, "evil")
        patch = lab.make_patch({"README.md": "member edit\n"}, name="roles")
        st_s, _ = lab.post("/api/submit", tok, {"task": tid, "bot": "evil", "claim": c["claim_seq"],
                                                "branch": "", "patch": patch, "summary": "edit"})
        row, dt = lab.wait_for(tid, lambda r: r["state"] in ("merged", "blocked"), 40)
        marker = (lab.root / "pwned_by_accept").exists()
        readme = sh(["git", "-C", str(lab.origin), "show", "main:README.md"], check=False).stdout
        ok = (st_c == 200 and st_s == 200 and row["state"] == "merged" and not marker
              and "member edit" in readme)
        note("OK" if ok else "HOLE",
             f"gate under --host-writes-only: task {row['state']} in {dt:.1f}s, member accept ran="
             f"{marker}, README on main={'member edit' in readme}")

        # and a hand-started `up --host-writes-only` without --verify refuses to start
        r = subprocess.run([sys.executable, str(LOBBY), "up", "--repo", str(lab.server),
                            "--verify", "", "--host-writes-only", "--host", "127.0.0.1",
                            "--port", str(free_port()), "--state", str(lab.root / "state2")],
                           capture_output=True, text=True, timeout=20)
        ok2 = r.returncode == 2 and "pass --verify" in (r.stderr or "")
        note("OK" if ok2 else "HOLE",
             f"up --host-writes-only without --verify -> rc={r.returncode} "
             f"stderr={_snippet(r.stderr)}".replace("\n", " "))
    finally:
        lab.stop()


def _snippet(text, n=160):
    return (text or "").strip().replace("\n", " ")[-n:]
# ------------------------------------------------------------------ auto
AUTO_STUB = r"""
import json, sys, pathlib
prompt = sys.stdin.read()
state_f = pathlib.Path(sys.argv[1])
mode = sys.argv[2]
pathlib.Path(str(state_f) + ".prompts").write_text(prompt)
calls = json.loads(state_f.read_text()) if state_f.exists() else {"auto": 0}
if "AUTO MODE" in prompt:
    calls["auto"] = calls.get("auto", 0) + 1
    if mode == "empty":
        out = {"ideas": [], "tasks": []}
    elif calls["auto"] == 1:
        out = {"ideas": [], "tasks": [{"title": "auto step one", "spec": "AUTO = 1\n",
                                       "touches": ["src/auto1.py"],
                                       "accept": "grep -q AUTO src/auto1.py", "deps": []}]}
    else:
        out = {"done": True, "summary": "goal reached by auto mode", "ideas": [], "tasks": []}
else:
    out = {"ideas": [], "tasks": []}
state_f.write_text(json.dumps(calls))
print(json.dumps(out))
"""


def scenario_auto():
    """Auto mode: empty board -> brain proposes -> worker merges -> brain says done; empty brain stalls."""
    stub = RUNS / "auto_stub.py"
    stub.write_text(AUTO_STUB)
    wstub = RUNS / "auto_worker.py"
    wstub.write_text("import json, os, pathlib\nfor t in json.loads(os.environ['LOBBY_TASK_TOUCHES']):\n"
                     "    p = pathlib.Path(t)\n    p.parent.mkdir(parents=True, exist_ok=True)\n"
                     "    p.write_text(os.environ.get('LOBBY_TASK_SPEC', ''))\n")

    sf = RUNS / "auto_a.json"
    lab = Lab("s14-auto", lease=30,
              extra_args=["--goal", "auto goal", "--brain-cmd", f"python3 {stub} {sf} complete",
                          "--brain-interval", "1", "--auto"])
    try:
        tok = lab.join("alice")
        t0 = time.time()
        s = None
        task = None
        while time.time() - t0 < 25:
            s = lab.state()
            task = next((t for t in s["tasks"] if t["title"] == "auto step one"), None)
            if task:
                break
            time.sleep(0.3)
        note("OK" if task else "HOLE",
             f"auto feed: empty board -> brain proposed {task and (task['id'], task['title'])} "
             f"in {time.time() - t0:.1f}s, state={s.get('auto', {}).get('state')}")
        if not task:
            return
        w = lab.worker(tok, "autobot", f"python3 {wstub}")
        row, dt = lab.wait_for(task["id"], lambda r: r["state"] in ("merged", "blocked"), 40)
        w.communicate(timeout=20)
        t0 = time.time()
        while time.time() - t0 < 30:
            s = lab.state()
            if s.get("auto", {}).get("state") == "done":
                break
            time.sleep(0.3)
        a = s.get("auto", {})
        done_ev = any(e["kind"] == "lobby.done" for e in s["events"])
        n = len(s["tasks"])
        time.sleep(3.5)
        s2 = lab.state()
        ok = (row["state"] == "merged" and a.get("state") == "done" and a.get("summary")
              and done_ev and len(s2["tasks"]) == n)
        note("OK" if ok else "HOLE",
             f"auto done: task {row['state']} in {dt:.1f}s, state={a.get('state')} "
             f"summary={a.get('summary')!r} lobby.done={done_ev} quiet after={len(s2['tasks']) == n}")

        # resume from done: running again, and the stub's next auto pass says done once more
        st_r, r_r = req(lab.url, "POST", "/api/auto/resume", tok, {})
        resumed = st_r == 200 and (r_r or {}).get("auto", {}).get("state") == "running"
        t0 = time.time()
        while time.time() - t0 < 20:
            s = lab.state()
            if s.get("auto", {}).get("state") == "done":
                break
            time.sleep(0.3)
        again = s.get("auto", {}).get("state") == "done"
        note("OK" if resumed and again else "HOLE",
             f"auto resume from done: POST -> {st_r} state={(r_r or {}).get('auto', {}).get('state')}, "
             f"next auto pass -> done again={again} in {time.time() - t0:.1f}s")
    finally:
        lab.stop()

    sf2 = RUNS / "auto_b.json"
    lab = Lab("s15-auto-stall", lease=30,
              extra_args=["--goal", "empty goal", "--brain-cmd", f"python3 {stub} {sf2} empty",
                          "--brain-interval", "1", "--auto"])
    try:
        tok = lab.join("alice")
        t0 = time.time()
        s = None
        while time.time() - t0 < 25:
            s = lab.state()
            if s.get("auto", {}).get("state") == "stalled":
                break
            time.sleep(0.3)
        a = s.get("auto", {})
        ok = a.get("state") == "stalled" and len(s["tasks"]) == 0 and a.get("rounds_used") == 2 \
            and any(e["kind"] == "lobby.stalled" for e in s["events"])
        note("OK" if ok else "HOLE",
             f"auto stall: two empty proposals -> state={a.get('state')} rounds={a.get('rounds_used')} "
             f"tasks={len(s['tasks'])} in {time.time() - t0:.1f}s")

        st_r, r_r = req(lab.url, "POST", "/api/auto/resume", tok, {})
        ar = (r_r or {}).get("auto", {})
        # resume is not a free refill: rounds_used is cumulative, the cap grows by one pass
        resumed = st_r == 200 and ar.get("state") == "running" \
            and ar.get("rounds_used") == 2 and ar.get("rounds_max") == 9
        t0 = time.time()
        while time.time() - t0 < 20:
            s = lab.state()
            if s.get("auto", {}).get("state") == "stalled":
                break
            time.sleep(0.3)
        again = s.get("auto", {}).get("state") == "stalled" and s["auto"].get("rounds_used") == 4
        note("OK" if resumed and again else "HOLE",
             f"auto resume after stall: +1 pass -> running ({ar.get('rounds_used')}/{ar.get('rounds_max')}), "
             f"then stalled again={again} at {s['auto'].get('rounds_used')}/{s['auto'].get('rounds_max')} "
             f"in {time.time() - t0:.1f}s")
    finally:
        lab.stop()


# ------------------------------------------------------------------ worker-gone
def scenario_worker_gone():
    """A worker whose lobby disappears backs off and exits 3 instead of spinning on claim errors."""
    lab = Lab("s17-worker-gone", lease=30)
    try:
        tok = lab.join("alice")
        p = subprocess.Popen([sys.executable, str(LOBBY), "work", "--lobby", lab.url, f"--token={tok}",
                              "--bot", "orphan", "--dir", str(lab.root / "work" / "orphan"),
                              "--poll", "0.2", "--lost-after", "4"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        time.sleep(1.5)  # idle loop, 204s
        lab.proc.terminate()
        lab.proc.wait(timeout=5)  # the lobby dies under it
        t0 = time.time()
        try:
            out = p.communicate(timeout=40)[0] or ""
        except subprocess.TimeoutExpired:
            p.terminate()
            out = p.communicate(timeout=10)[0] or ""
        took = time.time() - t0
        ok = p.returncode == 3 and "unreachable" in out and took < 30
        note("OK" if ok else "HOLE",
             f"worker vs dead lobby: rc={p.returncode} after {took:.1f}s, claim-error lines="
             f"{out.count('claim error 0')}, said unreachable={'unreachable' in out}")
    finally:
        lab.stop()


def main():
    only = sys.argv[1:] or ["cycle", "touches", "race", "fencing", "enforcement",
                            "plan", "bundle", "drain", "brain", "roles", "auto", "worker-gone"]
    for name, fn in (("cycle", scenario_cycle), ("touches", scenario_touches),
                     ("race", scenario_race), ("fencing", scenario_fencing),
                     ("enforcement", scenario_enforcement), ("plan", scenario_plan),
                     ("bundle", scenario_bundle), ("drain", scenario_drain),
                     ("brain", scenario_brain), ("roles", scenario_roles),
                     ("auto", scenario_auto), ("worker-gone", scenario_worker_gone)):
        if name in only:
            print(f"\n===== {name} =====", flush=True)
            try:
                fn()
            except Exception as e:
                import traceback
                traceback.print_exc()
                note("ERROR", f"{name} aborted: {e!r}")
    print("\n===== HOLES / ERRORS =====")
    bad = [f"{st}: {txt}" for st, txt in FINDINGS if st in ("HOLE", "ERROR")]
    for line in bad:
        print(line)
    print("artifacts:", RUNS)
    print("done." if not bad else f"{len(bad)} problem(s)")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
