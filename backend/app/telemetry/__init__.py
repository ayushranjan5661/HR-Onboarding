"""inducta-python-telemetry-shim.

Writes the telemetry defined in docs/Inducta-Agent-Telemetry.json (events
and per-run logging fields) as JSONL, one file per agent per day, for the
four Inducta agents. It wraps the agents from outside; no agent code
changes and no return value or exception is altered.

    from app import telemetry
    telemetry.install()          # once, at startup (app/main.py)

Settings (environment or the project .env):
    TELEMETRY_ENABLED=true                 # false switches it off entirely
    TELEMETRY_DIR=logs/telemetry           # relative to backend/
    TELEMETRY_PRICE_INPUT_PER_1K=0         # Azure OpenAI price, for `cost`
    TELEMETRY_PRICE_OUTPUT_PER_1K=0

Metrics and alert checks over the files:  python -m app.telemetry.report
"""
from app.telemetry import core

_installed = False


def install() -> bool:
    """Wrap the agents. Safe to call twice; never raises. Returns True when
    telemetry is on."""
    global _installed
    try:
        core.config = core.Config.load()
        if not core.config.enabled or _installed:
            return core.config.enabled
        from app.telemetry import agents, connector
        connector.install()
        agents.install_all()
        _installed = True
    except Exception as exc:     # telemetry must never stop the app
        core.config.enabled = False
        print(f"[telemetry] disabled: {type(exc).__name__}: {exc}")
    return core.config.enabled


def uninstall() -> None:
    global _installed
    core.uninstall()
    _installed = False
