# Build Lobby — Hermes Desktop plugin

A button in Hermes for a live multiplayer build. See the repository README for the whole
picture; this folder is the desktop half.

## Install

```bash
cp -r plugin ~/.hermes/profiles/<your-profile>/plugins/lobby-multiplayer
hermes plugins enable lobby-multiplayer
# restart the desktop app, then: Capabilities → Plugins → search "lobby" → flip Build Lobby on
```

Why the toggle: a unified package's desktop half is copied to
`~/.hermes/desktop-plugins/lobby-multiplayer/` with a package marker and ships **opt-in**.
The backend routes (`/api/plugins/lobby-multiplayer/*`) mount when the agent half is
enabled; a gateway that was already running needs one restart to pick up a changed
`plugin_api.py`.

Needs the `lobby-multiplayer` skill installed (`scripts/lobby.py`) — it is the engine.

## What it adds

- `/lobby` page, sidebar row **Build Lobby** (under SESSIONS), ⌘K **Open Build Lobby**.
- The page: pick a clean checkout, the idea, the proof command, Public link (cloudflared
  quick tunnel) and Auto mode → **Open lobby**; then invite code + link, brief (text, links,
  images), live board, ideas with the master brain's verdicts, room chat, **Ask the master
  brain now**, **Resume auto**.
- Backend routes under `/api/plugins/lobby-multiplayer/`: `GET /status`, `POST /start`,
  `POST /stop`, `GET /board`, `POST /invite`, `POST /brief`, `POST /idea`, `POST /brain`,
  `POST /auto/resume`, `POST /plan`, `POST /note`, `GET /brief/{id}/raw`.
- Guard rails wired here: a Public link demands "Proof it works" and starts the lobby with
  `--gate-verify-only --host-writes-only`; Auto mode demands "Proof it works" too; the
  backend uses the lobby's host code for its own calls.

## What it runs and reaches

- Starts the lobby server as a child process: `python3 <skills>/lobby-multiplayer/scripts/lobby.py up …`
  on `127.0.0.1`, one lobby at a time. State lives in `~/.lobby/desktop-<ts>/` (or
  `$LOBBY_HOME`), with the host code at `host.token` (0600).
- Runs `git` in the checkout you pick (status, worktrees, merges, push to its `origin`), and
  reads that checkout's branches and diffs for the board.
- **Public link** (opt-in tick) runs `cloudflared tunnel --url <local url>` and exposes the
  lobby on a `https://*.trycloudflare.com` address until you untick it or stop the lobby.
  The plugin never reaches any other third-party service; the master brain calls your own
  configured model provider through Hermes.
- No telemetry, no self-updater, no credential store: no env secrets, no files outside the
  state dir and the checkout you chose.

## Files

```
plugin.yaml           agent-half manifest
__init__.py           agent half (no tools/hooks — the page + routes are the product)
dashboard/            manifest.json + plugin_api.py (starts/stops the lobby, proxies its API)
desktop/plugin.js     the page (plain ESM, jsx() calls, @hermes/plugin-sdk only)
```
