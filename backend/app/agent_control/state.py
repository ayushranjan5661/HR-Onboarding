"""Pause switch and rate limit for the agents.

Pause state lives in the `agent_controls` table so it survives a restart and
is read by every worker. Reads are cached for a few seconds: a pause takes
effect within CACHE_TTL_S everywhere, and at once in the worker that set it.
If the database cannot be read, the last known state is kept.

Rate-limit counters are in memory, per worker (the app runs one worker).
When an agent makes more model/OCR calls than its registry limit allows in
the window, it is paused here and stays paused until the Master Admin
resumes it.
"""
from __future__ import annotations

import threading
import time
from collections import deque

from app.agent_control import registry

CACHE_TTL_S = 5.0
SYSTEM_ACTOR = "System (rate limit)"

_lock = threading.Lock()
_cache: dict[str, dict] = {}
_cache_at = 0.0
_calls: dict[str, deque] = {}
_held: set[str] = set()       # tripped but not saved: paused in this worker anyway
_table_ready = False


# ---------------------------------------------------------------------------
# Storage (tests replace _load_all and _persist)
# ---------------------------------------------------------------------------
def _ensure_table():
    global _table_ready
    if not _table_ready:
        from app.database import engine
        from app.models import AgentControl
        AgentControl.__table__.create(bind=engine, checkfirst=True)
        _table_ready = True


def _load_all() -> dict[str, dict]:
    from app.database import SessionLocal
    from app.models import AgentControl
    _ensure_table()
    db = SessionLocal()
    try:
        return {r.agent_id: {"paused": bool(r.paused), "reason": r.reason,
                             "changed_by": r.changed_by, "changed_at": r.changed_at}
                for r in db.query(AgentControl).all()}
    finally:
        db.close()


def _persist(agent_id: str, paused: bool, reason: str | None, *, actor_id=None,
             actor_name: str, actor_role: str, db=None) -> None:
    """Write the switch and its audit row. With `db` the caller commits;
    without one (the rate limit tripping) a session is opened and committed."""
    from app.database import SessionLocal
    from app.models import AgentControl, StaffAuditLog
    _ensure_table()
    own = db is None
    db = db or SessionLocal()
    try:
        row = db.get(AgentControl, agent_id) or AgentControl(agent_id=agent_id)
        row.paused, row.reason, row.changed_by = paused, reason, actor_name
        db.add(row)
        db.add(StaffAuditLog(
            actor_id=actor_id, actor_name=actor_name, actor_role=actor_role,
            action="AGENT_PAUSED" if paused else "AGENT_RESUMED", target_type="AGENT",
            target_name=f"{agent_id} {registry.get(agent_id).name}", detail=reason))
        if own:
            db.commit()
    finally:
        if own:
            db.close()


# ---------------------------------------------------------------------------
# Pause switch
# ---------------------------------------------------------------------------
def _refresh(force: bool = False) -> dict[str, dict]:
    global _cache, _cache_at
    now = time.monotonic()
    if force or now - _cache_at > CACHE_TTL_S:
        try:
            fresh = _load_all()
            with _lock:
                _cache, _cache_at = fresh, now
        except Exception as exc:   # keep the last known state
            print(f"[agent_control] could not read pause state: {type(exc).__name__}: {exc}")
            _cache_at = now
    return _cache


def status(agent_id: str) -> dict:
    row = _refresh().get(agent_id) or {}
    if agent_id in _held:
        row = {**row, "paused": True, "reason": row.get("reason") or "Rate limit tripped (not saved)."}
    return {"paused": bool(row.get("paused")), "reason": row.get("reason"),
            "changed_by": row.get("changed_by"), "changed_at": row.get("changed_at")}


def is_paused(agent_id: str) -> bool:
    return status(agent_id)["paused"]


def set_paused(agent_id: str, paused: bool, *, reason: str | None, actor=None, db=None) -> None:
    """Pause or resume. `actor` is the HRUser doing it (None = the system)."""
    registry.get(agent_id)                     # unknown id -> KeyError
    _persist(agent_id, paused, reason,
             actor_id=getattr(actor, "id", None),
             actor_name=getattr(actor, "name", None) or SYSTEM_ACTOR,
             actor_role=getattr(actor, "role", None) or "SYSTEM", db=db)
    with _lock:
        _cache[agent_id] = {"paused": paused, "reason": reason,
                            "changed_by": getattr(actor, "name", None) or SYSTEM_ACTOR,
                            "changed_at": None}
        if not paused:
            _calls.pop(agent_id, None)         # a resume starts a fresh window
            _held.discard(agent_id)


# ---------------------------------------------------------------------------
# Rate limit
# ---------------------------------------------------------------------------
def _window(agent_id: str, now: float) -> deque:
    spec = registry.get(agent_id)
    dq = _calls.setdefault(agent_id, deque())
    while dq and now - dq[0] > spec.window_s:
        dq.popleft()
    return dq


def allow_call(agent_id: str) -> bool:
    """Count one model/OCR call. False (and the agent paused) when the limit
    is reached; the caller then takes its paused path for this call too."""
    spec = registry.get(agent_id)
    now = time.monotonic()
    with _lock:
        dq = _window(agent_id, now)
        if len(dq) < spec.max_calls:
            dq.append(now)
            return True
    reason = (f"Rate limit tripped: more than {spec.max_calls} calls in "
              f"{spec.window_s // 60} min. Check the telemetry before resuming.")
    try:
        set_paused(agent_id, True, reason=reason)
    except Exception as exc:
        # Could not persist: still hold the pause in this worker.
        print(f"[agent_control] rate-limit pause not saved: {type(exc).__name__}: {exc}")
        with _lock:
            _held.add(agent_id)
    return False


def usage(agent_id: str) -> int:
    with _lock:
        return len(_window(agent_id, time.monotonic()))


def reset_for_tests() -> None:
    global _cache, _cache_at
    with _lock:
        _cache, _cache_at = {}, 0.0
        _calls.clear()
        _held.clear()
