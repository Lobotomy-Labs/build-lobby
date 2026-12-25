"""Build Lobby backend: runs a lobby server on this machine and proxies its API.

Routes are mounted at /api/plugins/lobby-multiplayer/. The desktop page (desktop/plugin.js)
calls them through ctx.rest. One lobby at a time; all state in module globals because the
gateway process owns this router.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

router = APIRouter()

_HOME = Path.home()
_LOBBY_HOME = Path(os.environ.get("LOBBY_HOME") or (_HOME / ".lobby"))
_LOCK = threading.Lock()
_S: dict = {"proc": None, "tunnel": None, "port": None, "url": None, "advertise": None,
            "token": None, "repo": None, "goal": None, "verify": None, "state": None,
            "tunnel_url": None}


def _lobby_py() -> Path:
    here = Path(__file__).resolve()
    for cand in (here.parent.parent / "lobby.py",
                 _HOME / ".agents" / "skills" / "lobby-multiplayer" / "scripts" / "lobby.py",
                 Path(os.environ.get("HERMES_HOME", "")) / "skills" / "lobby-multiplayer"
                 / "scripts" / "lobby.py"):
        if cand.is_file():
            return cand
    raise HTTPException(500, "lobby.py not found: install the lobby-multiplayer skill "
                             "(~/.agents/skills/lobby-multiplayer/scripts/lobby.py)")


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _http(url: str, method: str = "GET", body=None, token: str | None = None,
          timeout: float = 30.0) -> tuple[int, dict | None]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("X-Lobby-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"error": raw.decode(errors="replace")[:300]}
        return e.code, payload
    except urllib.error.URLError as e:
        return 0, {"error": str(e.reason) if getattr(e, "reason", None) else str(e)}


def _wait(url: str, secs: float = 25.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < secs:
        st, _ = _http(url + "/api/state", timeout=2)
        if st == 200:
            return True
        time.sleep(0.2)
    return False


def _running() -> bool:
    return bool(_S["proc"] is not None and _S["proc"].poll() is None)


def _require() -> str:
    if not _running():
        raise HTTPException(409, "no lobby is running — open one first")
    return _S["url"]


def _body(payload: dict) -> dict:
    return payload if isinstance(payload, dict) else {}


@router.get("/status")
def status():
    running = _running()
    out = {"running": running, "url": _S["url"] if running else None,
           "advertise": _S["advertise"] if running else None,
           "tunnel": _S["tunnel_url"] if running else None,
           "repo": _S["repo"], "goal": _S["goal"], "verify": _S["verify"]}
    if running:
        st, s = _http(_S["url"] + "/api/state", timeout=5)
        if st == 200 and s:
            counts: dict[str, int] = {}
            for t in s.get("tasks", []):
                counts[t["state"]] = counts.get(t["state"], 0) + 1
            out["summary"] = {"members": len(s.get("members", [])), "tasks": counts,
                              "pending_ideas": sum(1 for i in s.get("ideas", []) if i["state"] == "pending"),
                              "brief": len(s.get("brief", []))}
    return out


@router.post("/start")
async def start(request: Request):
    global _S
    body = _body(await request.json())
    repo = str(body.get("repo") or "").strip()
    if not repo:
        raise HTTPException(400, "repo: the path of a clean git checkout on this machine")
    repo_p = Path(repo).expanduser().resolve()
    if not (repo_p / ".git").exists():
        raise HTTPException(400, f"{repo_p} is not a git working tree")
    dirty = subprocess.run(["git", "-C", str(repo_p), "status", "--porcelain"],
                           capture_output=True, text=True).stdout.strip()
    if dirty:
        raise HTTPException(400, "that checkout has uncommitted changes — commit or stash them first")
    with _LOCK:
        if _running():
            raise HTTPException(409, "a lobby is already running — stop it first")
        port = _free_port()
        state = _LOBBY_HOME / f"desktop-{int(time.time())}"
        state.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, str(_lobby_py()), "up", "--repo", str(repo_p),
               "--goal", str(body.get("goal") or ""), "--verify", str(body.get("verify") or ""),
               "--host", "127.0.0.1", "--port", str(port), "--state", str(state)]
        if body.get("brain", True):
            cmd.append("--brain")
        if body.get("auto"):
            if not str(body.get("verify") or "").strip():
                raise HTTPException(400, "Auto mode needs 'Proof it works' filled in — a done "
                                         "verdict only counts when that command passes on main")
            cmd.append("--auto")
        if body.get("tunnel"):
            # A public link means invitees can reach the lobby. Lock it down: the gate runs only
            # the host's verify (never a task's own accept command on this box), and the
            # host-only writes (brief, invites, plan, brain) need the host code.
            if not str(body.get("verify") or "").strip():
                raise HTTPException(400, "a public link needs 'Proof it works' filled in — the gate "
                                         "runs only that command once the lobby is reachable")
            cmd += ["--gate-verify-only", "--host-writes-only"]
        log = open(state / "server.log", "w")
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
        url = f"http://127.0.0.1:{port}"
        if not _wait(url, 25.0):
            proc.terminate()
            tail = (state / "server.log").read_text(errors="replace")[-600:]
            raise HTTPException(500, "the lobby server did not come up: " + tail)
        host_file = state / "host.token"
        try:
            token = host_file.read_text(encoding="utf-8").strip()
        except OSError:
            token = ""
        if not token:
            st, joined = _http(url + "/api/join", "POST", {"name": "desktop host"})
            token = (joined or {}).get("token") if st == 200 else None
        advertise = url
        tunnel = None
        tunnel_url = None
        if body.get("tunnel"):
            cf = shutil.which("cloudflared")
            if cf:
                tlog = open(state / "tunnel.log", "w")
                tunnel = subprocess.Popen([cf, "tunnel", "--url", url, "--no-autoupdate"],
                                          stdout=tlog, stderr=subprocess.STDOUT)
                t0 = time.time()
                while time.time() - t0 < 25:
                    m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com",
                                  (state / "tunnel.log").read_text(errors="replace"))
                    if m:
                        tunnel_url = m.group(0)
                        break
                    if tunnel.poll() is not None:
                        break
                    time.sleep(0.3)
                if tunnel_url:
                    advertise = tunnel_url
                else:
                    tunnel.terminate()
                    tunnel = None
        _S = {"proc": proc, "tunnel": tunnel, "port": port, "url": url, "advertise": advertise,
              "token": token, "repo": str(repo_p), "goal": str(body.get("goal") or ""),
              "verify": str(body.get("verify") or ""), "state": str(state),
              "tunnel_url": tunnel_url}
        return {"running": True, "url": url, "advertise": advertise, "tunnel": tunnel_url}


@router.post("/stop")
def stop():
    global _S
    with _LOCK:
        proc, tunnel = _S.get("proc"), _S.get("tunnel")
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        if tunnel is not None and tunnel.poll() is None:
            tunnel.terminate()
        _S = {"proc": None, "tunnel": None, "port": None, "url": None, "advertise": None,
              "token": None, "repo": _S.get("repo"), "goal": _S.get("goal"), "verify": _S.get("verify"),
              "state": _S.get("state"), "tunnel_url": None}
    return {"running": False}


@router.get("/brief/{bid}/raw")
def brief_raw(bid: int):
    """Proxy an image the host added to the brief (the lobby port is not the plugin's namespace)."""
    url = _require()
    try:
        with urllib.request.urlopen(f"{url}/api/brief/{bid}/raw", timeout=15) as r:
            return Response(content=r.read(), media_type=r.headers.get("Content-Type") or "application/octet-stream")
    except Exception as e:  # noqa: BLE001 - any failure here is simply "no image"
        raise HTTPException(404, f"no image on brief #{bid}: {e}")


@router.get("/board")
def board():
    """The lobby's whole public board (tasks, brief, ideas, chat) for the page."""
    url = _require()
    st, s = _http(url + "/api/state", timeout=10)
    if st != 200 or not s:
        raise HTTPException(502, f"lobby did not answer: {s}")
    return s


@router.post("/invite")
async def invite(request: Request):
    url = _require()
    try:
        body = _body(await request.json())
    except Exception:
        body = {}
    st, r = _http(url + "/api/invite", "POST", {"note": str(body.get("note") or "")}, _S["token"])
    if st != 200 or not r:
        raise HTTPException(502, f"invite failed: {r}")
    base = (_S.get("advertise") or url).rstrip("/")
    return {"code": r["code"], "link": f"{base}/i/{r['code']}",
            "local_link": f"{url}/i/{r['code']}"}


@router.post("/brief")
async def brief(request: Request):
    url = _require()
    st, r = _http(url + "/api/brief", "POST", _body(await request.json()), _S["token"], timeout=60)
    if st != 200:
        raise HTTPException(502, f"brief failed: {r}")
    return r


@router.post("/idea")
async def idea(request: Request):
    url = _require()
    st, r = _http(url + "/api/idea", "POST", _body(await request.json()), _S["token"])
    if st != 200:
        raise HTTPException(502, f"idea failed: {r}")
    return r


@router.post("/note")
async def note(request: Request):
    url = _require()
    st, r = _http(url + "/api/note", "POST", _body(await request.json()), _S["token"])
    if st != 200:
        raise HTTPException(502, f"note failed: {r}")
    return r


@router.post("/brain")
async def brain(request: Request):
    """Run one master-brain pass now (judges waiting ideas, may add tasks)."""
    url = _require()
    st, r = _http(url + "/api/brain", "POST", {}, _S["token"], timeout=620)
    if st != 200:
        raise HTTPException(502, f"brain failed: {r}")
    return r


@router.post("/auto/resume")
async def auto_resume(request: Request):
    """Resume auto mode after done / paused / stalled (clears the state and grants a fresh budget)."""
    url = _require()
    try:
        await request.json()
    except Exception:
        pass
    st, r = _http(url + "/api/auto/resume", "POST", {}, _S["token"])
    if st != 200:
        raise HTTPException(502, f"auto resume failed: {r}")
    return r


@router.post("/plan")
async def plan(request: Request):
    """Ask the host's Hermes to split the goal into tasks (the planner, not the brain)."""
    url = _require()
    try:
        body = _body(await request.json())
    except Exception:
        body = {}
    st, r = _http(url + "/api/plan", "POST", body, _S["token"], timeout=620)
    if st != 200:
        raise HTTPException(502, f"plan failed: {r}")
    return r
