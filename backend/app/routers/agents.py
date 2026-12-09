"""AI agent controls: Master Admin only (the developer account).

    GET  /admin/agents                    every agent: config, pause state, rate-limit use
    POST /admin/agents/{agent_id}/pause   stop it; every case goes to a person
    POST /admin/agents/{agent_id}/resume  start it again (and catch up held work)
    GET  /admin/agents/audit              pause/resume history (target_type AGENT)

Every pause and resume is written to staff_audit_log with the reason given.
Other roles get 403; they never see these rows in /admin/audit either.
"""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import agent_control
from app.agent_control import gates, registry, state
from app.database import get_db
from app.deps import get_current_master_admin
from app.models import HRUser, StaffAuditLog
from app.schemas import StaffAuditOut

router = APIRouter(prefix="/admin/agents", tags=["agents"])


class AgentOut(BaseModel):
    agent_id: str
    name: str
    agent_type: str
    risk_tier: str
    data_class: str
    config_version: str
    max_calls: int
    window_s: int
    calls_in_window: int
    paused: bool
    reason: Optional[str] = None
    changed_by: Optional[str] = None
    changed_at: Optional[datetime] = None
    paused_behaviour: str
    spec_doc: str
    safety_layer_installed: bool


class SwitchRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=300)


class ResumeRequest(BaseModel):
    reason: Optional[str] = Field(None, max_length=300)


def _spec(agent_id: str) -> registry.AgentSpec:
    try:
        return registry.get(agent_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Agent not found")


def _out(spec: registry.AgentSpec) -> AgentOut:
    st = state.status(spec.agent_id)
    return AgentOut(
        agent_id=spec.agent_id, name=spec.name, agent_type=spec.agent_type,
        risk_tier=spec.risk_tier, data_class=spec.data_class,
        config_version=spec.config_version, max_calls=spec.max_calls,
        window_s=spec.window_s, calls_in_window=state.usage(spec.agent_id),
        paused=st["paused"], reason=st["reason"], changed_by=st["changed_by"],
        changed_at=st["changed_at"], paused_behaviour=spec.paused_behaviour,
        spec_doc=spec.spec_doc, safety_layer_installed=agent_control.installed())


@router.get("", response_model=list[AgentOut])
def list_agents(current: HRUser = Depends(get_current_master_admin)):
    state._refresh(force=True)
    return [_out(s) for s in registry.AGENTS.values()]


@router.post("/{agent_id}/pause", response_model=AgentOut)
def pause_agent(agent_id: str, payload: SwitchRequest, db: Session = Depends(get_db),
                current: HRUser = Depends(get_current_master_admin)):
    spec = _spec(agent_id)
    state.set_paused(agent_id, True, reason=payload.reason.strip(), actor=current, db=db)
    db.commit()
    return _out(spec)


@router.post("/{agent_id}/resume", response_model=AgentOut)
def resume_agent(agent_id: str, payload: ResumeRequest | None = None,
                 db: Session = Depends(get_db),
                 current: HRUser = Depends(get_current_master_admin)):
    spec = _spec(agent_id)
    reason = ((payload.reason if payload else None) or "").strip() or "Resumed"
    state.set_paused(agent_id, False, reason=reason, actor=current, db=db)
    db.commit()
    try:
        queued = gates.on_resume(agent_id)
        if queued:
            print(f"[agent_control] {agent_id} resumed; {queued} held item(s) queued")
    except Exception as exc:     # catching up must not undo the resume
        print(f"[agent_control] {agent_id} catch-up failed: {type(exc).__name__}: {exc}")
    return _out(spec)


@router.get("/audit", response_model=list[StaffAuditOut])
def agent_audit(limit: int = 200, db: Session = Depends(get_db),
                current: HRUser = Depends(get_current_master_admin)):
    return (db.query(StaffAuditLog).filter(StaffAuditLog.target_type == "AGENT")
              .order_by(StaffAuditLog.created_at.desc(), StaffAuditLog.id.desc())
              .limit(min(limit, 1000)).all())
