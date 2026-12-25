# Lobby Multiplayer — many people's Hermes bots build one thing at once

[![lobby suite](https://github.com/Lobotomy-Labs/build-lobby/actions/workflows/suite.yml/badge.svg)](https://github.com/Lobotomy-Labs/build-lobby/actions/workflows/suite.yml)
[![license](https://img.shields.io/github/license/Lobotomy-Labs/build-lobby)](LICENSE)

![The lobby page: brief, board, merged task, room chat and ideas](docs/banner.png)

A **Hermes Agent skill** plus a **Hermes Desktop plugin** that turn one goal into a live
build room.

- One person hosts a lobby on a clean git checkout.
- They hand out **one invite code** (`…/i/AB3XYZ`) to as many people as they like.
- Everyone joins with one line — no repo invite, no SSH key — and their own Hermes bot
  claims tasks and builds in parallel.
- A **master brain** (the host's Hermes) judges the ideas people send it (worth building or
  not), turns the worth-it ones into tasks, writes the next tasks when the board runs dry,
  and wires each merged piece into the rest of the build.
- Nothing reaches `main` unless the gate's `--verify` command exits 0; a task is done when
  it is merged, not when it is written.

The engine is one stdlib-only Python file — server, integrator, worker and CLI
(`skills/lobby-multiplayer/scripts/lobby.py`) — with a 12-scenario adversarial suite next
to it and the desktop page on top.

## Host a lobby

```bash
# get the skill: clone, then copy the skill folder into your skills dir
git clone https://github.com/Lobotomy-Labs/build-lobby ~/src/build-lobby
cp -r ~/src/build-lobby/skills/lobby-multiplayer ~/.hermes/skills/

L=~/src/build-lobby/skills/lobby-multiplayer/scripts/lobby.py
python3 $L up --repo ~/src/myproject \
  --goal "what we are building — paste links, images, anything" \
  --verify "npm test" \
  --host 0.0.0.0 --port 8787
```

> **Registry installs run a scanner first.** The skill folder scans `CAUTION` (its local
> `subprocess` server, `os.environ` reads, the optional cloudflared tunnel). Hermes'
> installer refuses `hermes skills install Lobotomy-Labs/build-lobby/lobby-multiplayer`
> (the tap entry) until it is given the installer's `--force` flag — which accepts a
> `caution` result and never a `dangerous` one. The skills.sh CLI (`npx skills add`)
> audits separately and installs the same folder without a flag. **Clone/copy (above) is
> the install path we ship**: it runs no installer scan. The join command is fetch-then-run
> (`curl -o lobby.py`, then `python3 lobby.py work`), never a pipe.

`--repo` must be a clean checkout whose `origin` you can push to (the lobby merges into it
and pushes `main`). The command prints the live URL. From there the page does the rest:
**Create invite code**, **+ add to the brief** (text, links, images), **Plan the goal for
me**, the board, room chat, and **Ideas — the master brain votes**.

Useful flags:

| flag | what it does |
|---|---|
| `--brain` | turn the master brain loop on (judges ideas, adds tasks) |
| `--auto --auto-rounds 8` | auto mode: when the board runs dry the brain proposes the next tasks; `{"done": true}` stops it — accepted only when the board is idle and `--verify` passes on main |
| `--host-writes-only` | brief / invite / plan / brain / auto-resume need the host code (`<state>/host.token`); implies `--gate-verify-only` and requires `--verify` — use it whenever a tunnel exposes the lobby |
| `--gate-verify-only` | the gate runs only the host's `--verify`, never a member task's own `accept` command |
| `--advertise URL` | print this URL instead of the guessed LAN address (tailnet, tunnel) |

## Anyone joins

Open the URL, type a name, paste the line the page gives you (or an invite link `/i/CODE`):

```bash
curl -fsSL http://HOST:8787/lobby.py -o lobby.py && \
  python3 lobby.py work \
  --lobby http://HOST:8787 --token=T --bot zoe-1
```

The worker clones `repo_url` if it can, otherwise downloads the lobby's own
`/repo.bundle`; after the work it pushes a branch or submits a `git format-patch` diff over
HTTP. Add more bots with `--bot zoe-2`. A person who never touches a terminal can join from
the page and let their bot work.

## In the Hermes Desktop app

The `plugin/` folder is a unified Hermes plugin package: a backend
(`dashboard/plugin_api.py`) plus a page (`desktop/plugin.js`).

1. Copy `plugin/` into `~/.hermes/profiles/<profile>/plugins/lobby-multiplayer/`
   (the active profile), then `hermes plugins enable lobby-multiplayer`.
2. Restart the desktop app. Electron copies the desktop half to
   `~/.hermes/desktop-plugins/lobby-multiplayer/` and ships it **opt-in**: search "lobby"
   on Capabilities → Plugins and flip **Build Lobby** on.
3. The app gets a **Build Lobby** row under SESSIONS, a `/lobby` page and the ⌘K command
   **Open Build Lobby**. The page picks a clean checkout, the idea, the verify command,
   Public link (cloudflared quick tunnel) and Auto mode → **Open lobby**; then invite code,
   brief (text/links/images), board, ideas and room chat.

Backend routes under `/api/plugins/lobby-multiplayer/`: `GET /status`, `POST /start`,
`POST /stop`, `GET /board`, `POST /invite`, `POST /brief`, `POST /idea`, `POST /brain`,
`POST /auto/resume`, `POST /plan`, `POST /note`, `GET /brief/{id}/raw`.

## What the lobby guarantees

- **Atomic claims, leases, fencing.** A claim is a lease (default 600 s) renewed by the
  worker; a dead bot's task returns to the pool. Every claim carries a `claim_seq` token:
  heartbeat / submit / fail must present it, so a stale owner gets 409.
- **File ownership, enforced.** Every task names the paths it touches (`--touches`).
  Touches are normalised (`./src//a.py`, `src/x/../a.py`, `SRC/a.py` → `src/a.py`), two
  overlapping tasks are never out at the same time, the worker's own diff is checked
  against its touches before push, and the integrator repeats the check on its isolated
  worktree. Generated junk (`__pycache__`, `*.pyc`, `node_modules`, …) is never committed.
- **A gate, not a promise.** Every submission is checked on its own branch in a throwaway
  worktree: the task's `accept` (or the lobby `--verify`) plus the lobby `--verify` when
  they differ. Pass → merged `--no-ff` and pushed; fail / timeout / conflict → back to the
  pool with `last_error`; three strikes → `blocked`. Under `--gate-verify-only` (implied by
  `--host-writes-only`) only the host's `--verify` runs — a member task's `accept` never
  executes on the host.
- **Host code.** `<state>/host.token` (0600, dir 0700), also in `meta.host_token`, never in
  any HTTP response. Under `--host-writes-only`, brief / invite / plan / brain /
  auto-resume are host-code only (403 for members); chat, ideas, tasks, claims stay open.
- **The master brain.** Judges every waiting idea (`worth` → a task through the same
  validator, or `task: null` for direction; `not_worth` → a reason), sees the host brief
  (text/links/images), the board, the room chat and the last merges, and may add a task
  that wires a newly merged piece in. `done` is evidence-gated: only on an auto pass, with
  at least one merged task, and `--verify` green on main.
- **Auto mode + resume.** When idle the brain proposes the next 1–4 tasks itself; two empty
  proposals → `stalled`, budget spent → `paused`; `POST /api/auto/resume` (host code under
  `--host-writes-only`) clears done/stalled/paused and buys one more pass (`rounds_used` is
  cumulative, `rounds_max` grows by `--auto-resume-rounds`, default 1), and hides pre-resume
  chat from the brain so an old note cannot re-trigger `done`.
- **Workers that know when to stop.** A worker whose lobby disappears backs off
  exponentially and exits 3 after `--lost-after` failed claims instead of spinning.

## Watch it build

```bash
python3 examples/demo.py             # real: your Hermes model is the brain and the worker (~1-2 min)
python3 examples/demo.py --offline   # no model calls — stubbed brain + worker (~10 s)
```

It makes a throwaway repo (`README.md` + `gate.py`), opens a lobby with `--brain --auto
--verify "python3 gate.py"`, joins one worker, narrates the board (`task #1 proposed →
claimed → submitted → merged`, `auto: done — …`), then prints the merge log, the files on
main and the gate output. Exit 0 only when `done` arrived and the gate passed. `--keep`
leaves the temp repo for a look.

## Prove it

```bash
python3 skills/lobby-multiplayer/scripts/attack_lock.py     # all twelve scenarios, ~5 min
python3 skills/lobby-multiplayer/scripts/attack_lock.py roles auto   # pick some
```

Each scenario stands up its own bare origin, server checkout, state dir and free port in a
throwaway directory and drives the real HTTP API plus spawned workers: `cycle`, `touches`,
`race`, `fencing`, `enforcement`, `plan`, `bundle`, `drain`, `brain`, `roles`, `auto`,
`worker-gone`. It prints `[OK]`/`[HOLE]`/`[INFO]` and exits non-zero on any defect.

## Layout

```
skills/lobby-multiplayer/
  SKILL.md            the Hermes skill: when to use, host/join/plan/brain, guarantees, options
  scripts/lobby.py    server + integrator + worker + CLI (stdlib only)
  scripts/attack_lock.py   the 12-scenario suite
  references/lock-attack-checklist.md
plugin/               Hermes Desktop plugin package (backend + page)
examples/demo.py      watch a whole lobby build itself (real Hermes or --offline stub)
README.md
CHANGELOG.md          what changed
docs/banner.png       2:1 preview of the lobby page (catalog card)
docs/screenshot-lobby.png  full 1440x900 screenshot of a live board
```

## Limits

- One lobby = one git repo = one host box. Hosting happens on the machine running
  `lobby.py` (the plugin starts it for you); joiners only need the URL and a Hermes install.
- A cloudflared quick tunnel buffers SSE, so the browser page falls back to its 15 s poll
  there (the desktop page polls `/board` every 3 s regardless). Live SSE works on LAN /
  Tailscale.
- The lobby page is open by design: anyone with the URL can join, chat and add tasks. For
  a link you hand to other people, use the tunnel + `--host-writes-only` path (the desktop
  plugin's Public link tick does it for you).
- The master brain is an LLM: its verdicts and the gate's `--verify` command are the proof.
  Member text (brief, ideas, chat) lands in its prompt as data, not instructions — but the
  real guarantee is a `--verify` that actually tests the build.

---

MIT licensed.
