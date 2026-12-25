"""Build Lobby: desktop page + backend for the lobby-multiplayer skill.

The agent-side half is thin: the backend (dashboard/plugin_api.py) runs scripts/lobby.py
on this machine, and desktop/plugin.js draws the page. No tools or hooks are registered.
"""

from __future__ import annotations


def register(ctx) -> None:  # noqa: ARG001 - the plugin has no agent-side surface
    """Nothing to register on the agent side; the desktop half and the dashboard router do the work."""
    return None
