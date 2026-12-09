"""Shared safety layer for the INDUCTA agents (LevelShift agent standard,
"Option 2: wrap, don't rebuild").

    registry.py  versioned per-agent config: type, risk tier, data class, limits
    state.py     pause switch (DB, Master Admin only) and rate limit (auto-pause)
    guard.py     untrusted-input guard (prompt-injection phrases)
    gates.py     puts the three in front of each agent's entry points

    from app import agent_control
    agent_control.install()      # once at startup, BEFORE telemetry.install()

The pause endpoints are in app/routers/agents.py (Master Admin only).
Specs and the controls map: docs/agents/.
"""
from app.agent_control import gates, registry, state

_installed = False


def install() -> None:
    """Never raises: a failure here is printed and the agents run ungated,
    which the Agents page then shows as 'safety layer not installed'."""
    global _installed
    if _installed:
        return
    try:
        gates.install_all()
        _installed = True
    except Exception as exc:
        print(f"[agent_control] NOT installed: {type(exc).__name__}: {exc}")


def installed() -> bool:
    return _installed


def uninstall() -> None:
    global _installed
    gates.uninstall()
    state.reset_for_tests()
    _installed = False


__all__ = ["install", "installed", "uninstall", "registry", "state", "gates"]
