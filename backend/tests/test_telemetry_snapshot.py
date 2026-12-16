"""Daily snapshot for the AI CoE portal: agent status, control changes and
dashboard KPIs, with no names leaving the app.

Run from backend/:  ../myenv/Scripts/python.exe -m pytest tests/test_telemetry_snapshot.py -q
"""
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import database
from app.agent_control import registry, state
from app.database import Base
from app.models import Candidate, CandidateStage, CandidateType, HRUser, StaffAuditLog
from app.telemetry import snapshot

OUT = Path(__file__).parent / "_snapshot_out"   # tempfile hangs on this machine
NOW = datetime.now(timezone.utc)


@pytest.fixture()
def env(monkeypatch):
    shutil.rmtree(OUT, ignore_errors=True)
    monkeypatch.setenv("TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TELEMETRY_DIR", str(OUT))
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", Session)
    monkeypatch.setattr(state, "status", lambda a: {
        "paused": a == "INDUCTA-AG-03",
        "reason": "Rate limit tripped: more than 100 calls" if a == "INDUCTA-AG-03" else None})
    db = Session()
    hr = HRUser(name="Asha HR", email="hr@example.com", password_hash="x", role="HR")
    db.add(hr)
    db.flush()
    db.add(Candidate(name="Secret Person", email="secret@example.com", password_hash="x",
                     stage=CandidateStage.INVITED, candidate_type=CandidateType.EXPERIENCED,
                     created_by_hr_id=hr.id, assigned_hr_id=hr.id,
                     created_at=NOW - timedelta(days=3)))
    db.add(StaffAuditLog(actor_name="System (rate limit)", actor_role="SYSTEM",
                         action="AGENT_PAUSED", target_type="AGENT",
                         target_name="INDUCTA-AG-03 Reference Email Assistant",
                         detail="Rate limit tripped: more than 100 calls in 60 min."))
    db.add(StaffAuditLog(actor_name="Master", actor_role="MASTER_ADMIN",
                         action="AGENT_RESUMED", target_type="AGENT",
                         target_name="INDUCTA-AG-01 Smart Pre-fill", detail="private note"))
    db.commit()
    db.close()
    yield
    shutil.rmtree(OUT, ignore_errors=True)


def _records():
    out = []
    for p in OUT.glob("INDUCTA-*_*.jsonl"):
        out += [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()]
    return out


def test_snapshot_writes_all_three_kinds(env):
    counts = snapshot.write()
    assert counts == {"agent_status": len(registry.AGENTS), "control_change": 2,
                      "kpi_snapshot": len(snapshot.KPI_PERIODS)}
    recs = _records()

    status = {r["agent_id"]: r for r in recs if r["event"] == "agent_status"}
    assert set(status) == set(registry.AGENTS)
    assert status["INDUCTA-AG-03"]["kill_switch"] == "paused"
    assert status["INDUCTA-AG-03"]["paused_by"] == "system"
    assert status["INDUCTA-AG-01"]["kill_switch"] == "clear"
    assert status["INDUCTA-AG-01"]["config_version"] == "1.0.0"

    changes = [r for r in recs if r["event"] == "control_change"]
    assert {(c["agent_id"], c["action"], c["trigger"]) for c in changes} == {
        ("INDUCTA-AG-03", "pause", "rate_limit"), ("INDUCTA-AG-01", "resume", "admin")}

    kpi = [r for r in recs if r["event"] == "kpi_snapshot"]
    assert {k["agent_id"] for k in kpi} == {snapshot.KPI_AGENT_ID}
    k90 = next(k for k in kpi if k["period_days"] == 90)
    assert k90["kpis"]["invited"] == 1 and k90["funnel"][0]["count"] == 1


def test_no_names_or_free_text_leave_the_app(env):
    snapshot.write()
    raw = "".join(p.read_text(encoding="utf-8") for p in OUT.glob("INDUCTA-*_*.jsonl"))
    for secret in ("Secret Person", "secret@example.com", "Asha HR", "Master", "private note"):
        assert secret not in raw


def test_second_run_same_day_adds_nothing_new(env):
    snapshot.write()
    again = snapshot.write()
    assert again["control_change"] == 0 and again["kpi_snapshot"] == 0
