"""AI hiring report (INDUCTA-AG-05): facts hold group totals only, small
groups hide rates and salaries, the rule report stands alone, model output is
cleaned and checked, reports are saved, and the pause switch works.

Run from backend/:  ../myenv/Scripts/python.exe -m pytest tests/test_hiring_report.py -q
"""
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import agent_control
from app.agent_control import state
from app.agents import hiring_report
from app.config import settings
from app.database import Base
from app.models import (AIHiringReport, Candidate, CandidateStage, CandidateType, CIFDetails,
                        FormStatus, FormSubmission, FormType, HRUser)
from app.routers import dashboard

NOW = datetime.now(timezone.utc)


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture
def master(db):
    m = HRUser(name="Master", email="m@example.com", password_hash="x", role="MASTER_ADMIN")
    db.add(m)
    db.commit()
    return m


@pytest.fixture
def no_llm(monkeypatch):
    monkeypatch.setattr(settings, "AZURE_OPENAI_ENDPOINT", "")


def _cand(db, n, ctype, stage, days_ago=5, ctc=None, source="Naukri", city="Pune"):
    c = Candidate(name=f"Person Secret{n}", email=f"secret{n}@example.com", password_hash="x",
                  stage=stage, candidate_type=ctype, created_at=NOW - timedelta(days=days_ago))
    db.add(c)
    db.flush()
    db.add(FormSubmission(candidate_id=c.id, form_type=FormType.CIF,
                          status=FormStatus.APPROVED if stage != CandidateStage.INVITED else FormStatus.PENDING,
                          sent_at=c.created_at,
                          submitted_at=None if stage == CandidateStage.INVITED else c.created_at + timedelta(days=1)))
    db.add(CIFDetails(candidate_id=c.id, source=source, declaration_place=city,
                      position_applied_for="Data Engineer",
                      current_ctc_lpa=str(ctc) if ctc else None,
                      expected_ctc_lpa=str(ctc * 1.3) if ctc else None,
                      notice_period_days="30", total_experience_yrs="4"))
    if stage == CandidateStage.ONBOARDING_COMPLETE:
        c.completed_at = NOW - timedelta(days=1)
    return c


@pytest.fixture
def data(db, master):
    # 4 experienced (3 complete), 2 freshers (too few to judge).
    for n in range(4):
        _cand(db, n, CandidateType.EXPERIENCED,
              CandidateStage.ONBOARDING_COMPLETE if n < 3 else CandidateStage.INVITED, ctc=10 + n)
    for n in range(4, 6):
        _cand(db, n, CandidateType.FRESHER, CandidateStage.INVITED, ctc=4, source="Campus")
    db.commit()


def test_facts_hold_no_personal_data(db, data):
    facts = hiring_report.build_facts(db, 90)
    text = json.dumps(facts, default=str)
    assert "Secret" not in text and "example.com" not in text
    assert facts["overview"]["invited"] == 6 and facts["overview"]["all_forms_filled"] == 3
    exp = next(r for r in facts["by_category"] if r["group"] == "Experienced")
    assert exp["completion_rate_pct"] == 75.0
    assert exp["median_expected_ctc_lpa"] is not None
    fresher = next(r for r in facts["by_category"] if r["group"] == "Fresher")
    # Two freshers: count only, never a rate or anyone's salary.
    assert fresher["too_few_to_judge"] and "median_expected_ctc_lpa" not in fresher
    assert "completion_rate_pct" not in fresher


def test_rule_report_without_model(db, data, no_llm):
    out = hiring_report.generate(db, 90)
    assert out["generated_by"] == "rules" and out["model"] is None
    r = out["report"]
    assert set(r["sections"]) == set(hiring_report.SECTIONS)
    assert all(s["verdict"] and s["points"] for s in r["sections"].values())
    assert "Experienced" in r["sections"]["who"]["verdict"]
    assert "Fresher" not in r["sections"]["who"]["verdict"]       # too few to judge
    assert r["actions"] and r["confidence"]["level"] == "low"


def test_model_output_cleaned_and_numbers_checked(db, data, monkeypatch):
    monkeypatch.setattr(settings, "AZURE_OPENAI_ENDPOINT", "https://x")
    monkeypatch.setattr(settings, "AZURE_OPENAI_API_KEY", "k")
    monkeypatch.setattr(settings, "AZURE_OPENAI_DEPLOYMENT", "dep")
    sent = {}

    def fake(facts, draft):
        sent["facts"] = facts
        return {"headline": "Experienced hires convert at 75%.",
                "summary": ["Invite more experienced people; 4 were invited and 3 finished.",
                            "Hiring will reach 9999 next year."],
                "sections": {"who": {"verdict": "Target experienced.", "points": ["75% filled all forms."]},
                             "when": "not a dict"},
                "actions": [{"priority": "urgent", "action": "Do it", "why": "because"}, "junk"],
                "confidence": {"level": "low", "reason": "Little data."}}

    monkeypatch.setattr(hiring_report, "_llm_write", fake)
    out = hiring_report.generate(db, 90)
    assert out["generated_by"] == "llm" and out["model"] == "dep"
    r = out["report"]
    assert r["sections"]["who"]["verdict"] == "Target experienced."
    # Missing / malformed sections come from the rule report.
    assert r["sections"]["when"]["points"] and r["sections"]["salary"]["points"]
    assert r["actions"] == [{"priority": "medium", "action": "Do it", "why": "because"}]
    assert out["untraced_numbers"] == ["9999"]
    assert "Secret" not in json.dumps(sent["facts"], default=str)


def test_endpoints_save_and_reopen(db, data, master, no_llm):
    with pytest.raises(Exception):
        dashboard.create_ai_report(days=7, db=db, current=master)
    made = dashboard.create_ai_report(days=0, db=db, current=master)
    assert made["report"]["headline"] and made["created_by"] == "Master"
    assert db.query(AIHiringReport).count() == 1
    listed = dashboard.list_ai_reports(db=db, current=master)
    assert listed[0]["id"] == made["id"] and "facts" not in listed[0]
    again = dashboard.get_ai_report(report_id=made["id"], db=db, current=master)
    assert again["report"] == made["report"] and again["facts"]["overview"]["invited"] == 6
    sixty = dashboard.create_ai_report(days=60, db=db, current=master)
    assert sixty["period_days"] == 60
    assert dashboard.delete_ai_report(report_id=made["id"], db=db, current=master) == {"deleted": 1}
    assert [r["id"] for r in dashboard.list_ai_reports(db=db, current=master)] == [sixty["id"]]
    with pytest.raises(Exception):
        dashboard.delete_ai_report(report_id=made["id"], db=db, current=master)
    assert dashboard.delete_all_ai_reports(db=db, current=master) == {"deleted": 1}
    assert dashboard.list_ai_reports(db=db, current=master) == []


def test_pause_switch_writes_rule_report(db, data, monkeypatch):
    rows = {}
    monkeypatch.setattr(state, "_load_all", lambda: {k: dict(v) for k, v in rows.items()})
    monkeypatch.setattr(state, "_persist", lambda agent_id, paused, reason, **k: rows.__setitem__(
        agent_id, {"paused": paused, "reason": reason, "changed_by": "t", "changed_at": None}))
    state.reset_for_tests()
    agent_control.install()
    try:
        called = []
        monkeypatch.setattr(settings, "AZURE_OPENAI_ENDPOINT", "https://x")
        state.set_paused("INDUCTA-AG-05", True, reason="test")
        out = hiring_report.generate(db, 90)
        assert out["generated_by"] == "paused" and "paused" in out["note"]
        assert out["report"]["sections"]["who"]["points"] and not called
    finally:
        agent_control.uninstall()
        state.reset_for_tests()


def test_report_downloads_as_branded_pdf(db, data, master, no_llm):
    import pymupdf
    made = dashboard.create_ai_report(days=0, db=db, current=master)
    resp = dashboard.ai_report_pdf(report_id=made["id"], db=db, current=master)
    assert resp.media_type == "application/pdf"
    assert 'filename="LevelShift_AI_Hiring_Report_' in resp.headers["content-disposition"]
    doc = pymupdf.open(stream=resp.body, filetype="pdf")
    text = "".join(p.get_text() for p in doc)
    assert "AI Hiring Report" in text and made["report"]["headline"][:30] in " ".join(text.split())
    assert doc[0].get_drawings()          # logo and banner are vector drawings
    with pytest.raises(Exception):
        dashboard.ai_report_pdf(report_id=9999, db=db, current=master)
