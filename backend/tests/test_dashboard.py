"""Master Admin dashboard: timestamps, KPIs, funnel, attention list, location."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import dashboard_geo
from app.database import Base
from app.models import (BGVAddressHistory, Candidate, CandidateProfile, CandidateStage,
                        CandidateType, CIFDetails, FormStatus, FormSubmission, FormType, HRUser)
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
def hr(db):
    master = HRUser(name="Master", email="m@example.com", password_hash="x", role="MASTER_ADMIN")
    user = HRUser(name="Asha HR", email="hr@example.com", password_hash="x", role="HR")
    db.add_all([master, user])
    db.commit()
    return user


def _cand(db, hr, n, days_ago, stage=CandidateStage.INVITED, **kw):
    c = Candidate(name=f"C{n}", email=f"c{n}@example.com", password_hash="x", stage=stage,
                  candidate_type=CandidateType.EXPERIENCED, created_by_hr_id=hr.id,
                  assigned_hr_id=hr.id, created_at=NOW - timedelta(days=days_ago), **kw)
    db.add(c)
    db.flush()
    return c


def test_status_and_stage_changes_are_stamped(db, hr):
    c = _cand(db, hr, 1, 0)
    s = FormSubmission(candidate_id=c.id, form_type=FormType.CIF, status=FormStatus.PENDING)
    locked = FormSubmission(candidate_id=c.id, form_type=FormType.BGV)
    db.add_all([s, locked])
    assert s.sent_at is not None and locked.sent_at is None
    locked.status = FormStatus.PENDING
    assert locked.sent_at is not None
    c.stage = CandidateStage.ONBOARDING_COMPLETE
    assert c.completed_at is not None and c.rejected_at is None


def test_kpis_funnel_and_attention(db, hr):
    # Invited 10 days ago, CIF submitted 6 days ago, never reviewed -> overdue HR review.
    a = _cand(db, hr, 1, 10, CandidateStage.CIF_SUBMITTED)
    db.add(FormSubmission(candidate_id=a.id, form_type=FormType.CIF, status=FormStatus.SUBMITTED,
                          sent_at=NOW - timedelta(days=10), submitted_at=NOW - timedelta(days=6)))
    # Onboarded: invited 20 days ago, completed 2 days ago.
    b = _cand(db, hr, 2, 20)
    db.add(FormSubmission(candidate_id=b.id, form_type=FormType.CIF, status=FormStatus.APPROVED,
                          sent_at=NOW - timedelta(days=20), submitted_at=NOW - timedelta(days=18),
                          reviewed_at=NOW - timedelta(days=17), reviewed_by_hr_id=hr.id))
    db.add(FormSubmission(candidate_id=b.id, form_type=FormType.DOCUMENT_COLLECTION,
                          status=FormStatus.APPROVED, sent_at=NOW - timedelta(days=16),
                          submitted_at=NOW - timedelta(days=12), reviewed_at=NOW - timedelta(days=11)))
    b.stage = CandidateStage.ONBOARDING_COMPLETE
    b.completed_at = NOW - timedelta(days=2)
    # Invited long ago (outside a 30-day window).
    _cand(db, hr, 3, 200)
    db.commit()

    out = dashboard.dashboard(days=30, db=db, current=None)
    k = out["kpis"]
    assert k["invited"] == 2 and k["onboarded"] == 1
    assert k["median_days_to_onboard"] == 18.0
    assert k["awaiting_hr_review"] == 1 and k["overdue_reviews"] == 1
    assert k["success_rate_pct"] == 100.0

    funnel = [s["count"] for s in out["funnel"]]
    assert funnel == [2, 2, 1, 1, 1]

    cif = next(t for t in out["turnaround"] if t["form"] == "CIF")
    assert cif["median_fill_days"] == 3.0   # 4 days (a) and 2 days (b)
    assert cif["median_review_days"] == 1.0

    assert out["attention"][0]["candidate"] == "C1"
    assert out["attention"][0]["waiting_on"] == "HR"
    assert any(e["kind"] == "onboarded" for e in out["activity"])


def test_bad_period_rejected(db, hr):
    with pytest.raises(HTTPException):
        dashboard.dashboard(days=7, db=db, current=None)


def test_location_sources(db, hr):
    a = _cand(db, hr, 1, 1)
    db.add(BGVAddressHistory(candidate_id=a.id, address_type="Current", city="bangalore", state=""))
    b = _cand(db, hr, 2, 1)
    db.add(CandidateProfile(candidate_id=b.id, current_address="Flat 2, Gachibowli, Hyderabad 500032"))
    c = _cand(db, hr, 3, 1)
    db.add(CIFDetails(candidate_id=c.id, declaration_place="Pune", source="Campus"))
    db.commit()
    for cand in (a, b, c):
        db.refresh(cand)
    assert dashboard_geo.locate(a) == ("Bengaluru", "Karnataka")
    assert dashboard_geo.locate(b) == ("Hyderabad", "Telangana")
    assert dashboard_geo.locate(c) == ("Pune", "Maharashtra")

    out = dashboard.dashboard(days=30, db=db, current=None)
    assert {s["label"] for s in out["locations"]["states"]} == {"Karnataka", "Telangana", "Maharashtra"}
    assert {"label": "Campus", "count": 1} in out["sources"]


def test_journey(db, hr):
    a = _cand(db, hr, 1, 5, CandidateStage.CIF_SUBMITTED)
    db.add(FormSubmission(candidate_id=a.id, form_type=FormType.CIF, status=FormStatus.SUBMITTED,
                          sent_at=NOW - timedelta(days=5), submitted_at=NOW - timedelta(days=3)))
    db.commit()
    j = dashboard.journey(candidate_id=a.id, db=db, current=None)
    assert [e["kind"] for e in j["events"]] == ["invited", "sent", "submitted"]
    assert j["forms"][0]["fill_days"] == 2.0
    with pytest.raises(HTTPException):
        dashboard.journey(candidate_id=999, db=db, current=None)


def test_trend_counts_only_events_in_period(db, hr):
    # 31 days ago is outside the 30-day period but can sit in the first weekly bucket.
    for n, ago in enumerate((1, 5, 20, 31, 32)):
        _cand(db, hr, n, ago)
    db.commit()
    out = dashboard.dashboard(days=30, db=db, current=None)
    assert out["kpis"]["invited"] == 3
    assert sum(p["invited"] for p in out["trend"]["points"]) == 3


def test_workload_lists_any_reviewer(db, hr):
    sa = HRUser(name="Sam Super", email="sa@example.com", password_hash="x", role="SUPER_ADMIN")
    db.add(sa)
    db.flush()
    c = _cand(db, hr, 1, 3)
    db.add(FormSubmission(candidate_id=c.id, form_type=FormType.CIF, status=FormStatus.APPROVED,
                          submitted_at=NOW - timedelta(days=2), reviewed_at=NOW - timedelta(days=1),
                          reviewed_by_hr_id=sa.id))
    db.commit()
    rows = {r["name"]: r for r in dashboard.dashboard(days=30, db=db, current=None)["workload"]}
    assert rows["Sam Super"]["reviews_done"] == 1
