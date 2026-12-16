"""Daily snapshots for the AI CoE portal, written next to the agent JSONL so
app.telemetry.ship sends them with everything else.

    python -m app.telemetry.snapshot          # write today's snapshot now

Three kinds of record:
  * agent_status   one per agent: registry config, kill switch (saved state),
                   rate-limit settings (live use is on each run_started)
  * control_change one per pause / resume / rate-limit trip in staff_audit_log
                   (AGENT rows) since the last snapshot
  * kpi_snapshot   the Master Admin dashboard figures for 30 / 90 / 365 days
                   and all time, under agent_id TELEMETRY_KPI_AGENT_ID (default AG-05)

Only aggregate counts leave the app. The dashboard's activity feed, attention
list and staff workload carry names, so they are not part of the snapshot;
free-text pause reasons and actor names are not sent either.

State (last audit row sent, last KPI day) is kept in snapshot_state.json in
the telemetry directory, so re-running on the same day adds nothing twice.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone

from app.telemetry import core

# The portal accepts only registered agents, so the KPI records go under
# AG-05 (Hiring Report), the agent that reports on these same figures.
KPI_AGENT_ID = "INDUCTA-AG-05"
KPI_PERIODS = (30, 90, 365, 0)
# Dashboard sections that are aggregate counts only (no names).
KPI_SECTIONS = ("kpis", "funnel", "trend", "turnaround", "stages", "types",
                "sources", "doc_checks", "zoho", "thresholds")


def _state_file():
    return core.config.directory / "snapshot_state.json"


def _load_state() -> dict:
    try:
        return json.loads(_state_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    core.config.directory.mkdir(parents=True, exist_ok=True)
    _state_file().write_text(json.dumps(state), encoding="utf-8")


def _actor_kind(role: str | None) -> str:
    return "system" if (role or "").upper() == "SYSTEM" or not role else "master_admin"


def agent_status() -> int:
    from app.agent_control import registry, state
    n = 0
    for spec in registry.AGENTS.values():
        st = core.safe(state.status, spec.agent_id) or {}
        paused = bool(st.get("paused"))
        core.emit_standalone(
            spec.agent_id, "agent_status",
            agent_type=spec.agent_type, risk_tier=spec.risk_tier,
            data_class=spec.data_class, config_version=spec.config_version,
            kill_switch="paused" if paused else "clear",
            paused_by=(("system" if "rate limit" in (st.get("reason") or "").lower()
                        else "master_admin") if paused else None),
            rate_limit_max=spec.max_calls, rate_limit_window_s=spec.window_s)
        n += 1
    return n


def control_changes(db, state: dict) -> int:
    from app.models import StaffAuditLog
    last = int(state.get("last_audit_id") or 0)
    rows = (db.query(StaffAuditLog)
            .filter(StaffAuditLog.target_type == "AGENT", StaffAuditLog.id > last)
            .order_by(StaffAuditLog.id).all())
    for r in rows:
        agent_id = (r.target_name or "").split(" ", 1)[0] or "unknown"
        detail = (r.detail or "").lower()
        trigger = ("rate_limit" if "rate limit" in detail
                   else "admin" if _actor_kind(r.actor_role) == "master_admin" else "system")
        core.emit_standalone(
            agent_id, "control_change",
            action="pause" if r.action == "AGENT_PAUSED" else "resume",
            trigger=trigger, actor_kind=_actor_kind(r.actor_role),
            changed_at=r.created_at, audit_id=r.id)
        state["last_audit_id"] = r.id
    return len(rows)


def kpi_snapshot(db, state: dict) -> int:
    from app.routers import dashboard
    today = datetime.now(timezone.utc).date().isoformat()
    if state.get("last_kpi_day") == today:
        return 0
    n = 0
    for days in KPI_PERIODS:
        data = dashboard.dashboard(days=days, db=db, current=None)
        payload = {k: data.get(k) for k in KPI_SECTIONS}
        payload["locations_by_state"] = (data.get("locations") or {}).get("states")
        payload["activity_total"] = data.get("activity_total")
        payload["attention_total"] = data.get("attention_total")
        core.emit_standalone(core.env("TELEMETRY_KPI_AGENT_ID") or KPI_AGENT_ID,
                             "kpi_snapshot", source="master_admin_dashboard", period_days=days,
                             generated_at=data.get("generated_at"), **payload)
        n += 1
    state["last_kpi_day"] = today
    return n


def write() -> dict:
    """Write every snapshot record. Never raises; returns counts."""
    out = {"agent_status": 0, "control_change": 0, "kpi_snapshot": 0}
    try:
        core.config = core.Config.load()
        if not core.config.enabled:
            return out
        from app.database import SessionLocal
        state = _load_state()
        db = SessionLocal()
        try:
            out["agent_status"] = agent_status()
            out["control_change"] = control_changes(db, state)
            out["kpi_snapshot"] = kpi_snapshot(db, state)
        finally:
            db.close()
            _save_state(state)
    except Exception as exc:     # a snapshot failure must not stop the push
        print(f"[telemetry] snapshot failed: {type(exc).__name__}: {exc}")
    return out


if __name__ == "__main__":
    from app.utils import dns_fallback   # Azure Postgres needs DNS from a script
    dns_fallback.install()
    print(write())
    sys.exit(0)
