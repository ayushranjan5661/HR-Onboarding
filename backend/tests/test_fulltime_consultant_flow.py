"""Full Time Consultants: CIF -> Document Collection -> Consultant form.
Other consultant types keep the Consultant form alone."""
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import scope
from app.database import Base
from app.models import (Candidate, CandidateStage, CandidateType, FormStatus, FormSubmission,
                        FormType, HRUser)
from app.routers import hr
from app.schemas import DecisionRequest, ReviewSubmissionRequest


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    monkeypatch.setattr(scope, "get_scoped_candidate",
                        lambda db, cid, current: db.get(Candidate, cid))
    yield session
    session.close()


@pytest.fixture
def staff(db):
    user = HRUser(name="HR", email="hr@example.com", password_hash="x", role="SUPER_ADMIN")
    db.add(user)
    db.commit()
    return user


def _consultant(db, staff):
    c = Candidate(name="C", email="c@example.com", password_hash="x",
                  stage=CandidateStage.INVITED, candidate_type=CandidateType.ONDEMAND,
                  created_by_hr_id=staff.id, assigned_hr_id=staff.id)
    db.add(c)
    db.flush()
    db.add(FormSubmission(candidate_id=c.id, form_type=FormType.ONDEMAND,
                          status=FormStatus.PENDING))
    db.commit()
    return c


def _status(db, c, form):
    return db.query(FormSubmission).filter_by(candidate_id=c.id, form_type=form).one().status


def _visible(c):
    return {s.form_type for s in c.visible_submissions}


def test_full_time_switch_opens_cif_and_locks_consultant_form(db, staff):
    c = _consultant(db, staff)
    assert not c.fills_cif and _visible(c) == {FormType.ONDEMAND}

    hr.set_consultant_type(c.id, {"consultant_type": "FULLTIME"}, db, staff)
    db.refresh(c)
    assert c.consultant_with_cif and c.doc_variant == "EXPERIENCED"
    assert _status(db, c, FormType.CIF) == FormStatus.PENDING
    assert _status(db, c, FormType.ONDEMAND) == FormStatus.LOCKED

    # Back to On Demand before anything is submitted: Consultant form only again.
    hr.set_consultant_type(c.id, {"consultant_type": "ONDEMAND"}, db, staff)
    db.refresh(c)
    assert _status(db, c, FormType.ONDEMAND) == FormStatus.PENDING
    assert _visible(c) == {FormType.ONDEMAND}


def test_flow_cannot_change_after_first_submission(db, staff):
    c = _consultant(db, staff)
    c.stage = CandidateStage.CIF_SUBMITTED
    db.commit()
    with pytest.raises(HTTPException):
        hr.set_consultant_type(c.id, {"consultant_type": "FULLTIME"}, db, staff)
    # Between two Consultant-form-only types it still changes.
    hr.set_consultant_type(c.id, {"consultant_type": "C2C_ONDEMAND"}, db, staff)


def test_full_time_runs_cif_documents_then_consultant_form(db, staff):
    c = _consultant(db, staff)
    hr.set_consultant_type(c.id, {"consultant_type": "FULLTIME"}, db, staff)
    db.query(FormSubmission).filter_by(candidate_id=c.id, form_type=FormType.CIF).one().status = \
        FormStatus.SUBMITTED
    c.stage = CandidateStage.CIF_SUBMITTED
    db.commit()

    hr.approve_candidate(c.id, DecisionRequest(), db, staff)
    db.refresh(c)
    assert c.stage == CandidateStage.APPROVED_FOR_BGV
    assert _visible(c) == {FormType.CIF, FormType.DOCUMENT_COLLECTION, FormType.ONDEMAND}

    # Consultant form waits for the documents; no Declaration / BGV.
    assert hr._send_blocker(FormType.ONDEMAND, c, db)
    assert hr._send_blocker(FormType.BGV, c, db)
    assert hr._send_blocker(FormType.DECLARATION, c, db)
    assert hr._send_blocker(FormType.DOCUMENT_COLLECTION, c, db) is None

    doc = db.query(FormSubmission).filter_by(candidate_id=c.id,
                                             form_type=FormType.DOCUMENT_COLLECTION).one()
    doc.status = FormStatus.SUBMITTED
    db.commit()
    hr.review_submission(doc.id, ReviewSubmissionRequest(decision="APPROVED"), db, staff)
    assert hr._send_blocker(FormType.ONDEMAND, c, db) is None
    hr.send_form(c.id, "ONDEMAND", db, staff)
    assert _status(db, c, FormType.ONDEMAND) == FormStatus.PENDING

    with pytest.raises(HTTPException):
        hr.mark_onboarding_complete(c.id, db, staff)
    od = db.query(FormSubmission).filter_by(candidate_id=c.id, form_type=FormType.ONDEMAND).one()
    od.status = FormStatus.SUBMITTED
    db.commit()
    hr.review_submission(od.id, ReviewSubmissionRequest(decision="APPROVED"), db, staff)
    hr.mark_onboarding_complete(c.id, db, staff)
    db.refresh(c)
    assert c.stage == CandidateStage.ONBOARDING_COMPLETE


def test_on_demand_consultant_form_still_uses_the_decision(db, staff):
    c = _consultant(db, staff)
    od = db.query(FormSubmission).filter_by(candidate_id=c.id, form_type=FormType.ONDEMAND).one()
    od.status = FormStatus.SUBMITTED
    db.commit()
    with pytest.raises(HTTPException):
        hr.review_submission(od.id, ReviewSubmissionRequest(decision="APPROVED"), db, staff)


def test_full_time_set_before_this_flow_is_moved_to_cif_first(db, staff):
    from app import consultant_flow
    c = _consultant(db, staff)
    c.consultant_type = "FULLTIME"   # saved by the old code: Consultant form open, no CIF
    db.commit()
    consultant_flow.sync(db, c)
    assert _status(db, c, FormType.CIF) == FormStatus.PENDING
    assert _status(db, c, FormType.ONDEMAND) == FormStatus.LOCKED
    assert c.consultant_with_cif

    # Once the candidate has submitted, nothing is rearranged.
    c2 = Candidate(name="D", email="d@example.com", password_hash="x",
                   stage=CandidateStage.CIF_SUBMITTED, candidate_type=CandidateType.ONDEMAND,
                   consultant_type="FULLTIME", created_by_hr_id=staff.id, assigned_hr_id=staff.id)
    db.add(c2)
    db.commit()
    consultant_flow.sync(db, c2)
    assert not db.query(FormSubmission).filter_by(candidate_id=c2.id).count()


def test_consultant_form_prefills_from_cif_and_documents(db, staff, monkeypatch):
    from app.agents import prefill
    from app.models import CandidateProfile, CIFDetails, Document
    monkeypatch.setattr(prefill.os.path, "isfile", lambda p: True)
    c = _consultant(db, staff)
    db.add(CandidateProfile(candidate_id=c.id, full_name="Asha K", email="c@example.com",
                            contact_number="9999999999", date_of_birth="01/02/1990",
                            bank_ifsc_code="HDFC0001"))
    db.add(CIFDetails(candidate_id=c.id, blood_group="o +ve", linkedin_link="li/asha"))
    db.add(Document(candidate_id=c.id, form_type=FormType.DOCUMENT_COLLECTION,
                    field_key="aadhar_card", original_filename="a.pdf", stored_filename="a.dat"))
    db.commit()

    out = prefill.build_prefill(db, c.id, "ONDEMAND")
    values = {k: v["value"] for k, v in out["fields"].items()}
    assert values["full_name"] == "Asha K" and values["contact_number"] == "9999999999"
    assert values["blood_group"] == "O+" and values["linkedin_link"] == "li/asha"
    assert values["bank_ifsc_code"] == "HDFC0001"
    assert [d["target_field"] for d in out["documents"]] == ["aadhar_card"]



def test_stage_label_names_last_submitted_form(db, staff, monkeypatch):
    from datetime import datetime, timedelta
    monkeypatch.setattr(scope, "filter_candidates", lambda q, db, current: q)
    t = datetime(2026, 12, 1)
    c = _consultant(db, staff)
    c.stage = CandidateStage.CIF_SUBMITTED
    od = db.query(FormSubmission).filter_by(candidate_id=c.id).one()
    od.status, od.submitted_at = FormStatus.SUBMITTED, t
    emp = Candidate(name="E", email="e@example.com", password_hash="x",
                    stage=CandidateStage.APPROVED_FOR_BGV, candidate_type=CandidateType.EXPERIENCED,
                    created_by_hr_id=staff.id, assigned_hr_id=staff.id)
    new = Candidate(name="N", email="n@example.com", password_hash="x",
                    stage=CandidateStage.INVITED, candidate_type=CandidateType.EXPERIENCED,
                    created_by_hr_id=staff.id, assigned_hr_id=staff.id)
    db.add_all([emp, new])
    db.flush()
    db.add_all([
        FormSubmission(candidate_id=emp.id, form_type=FormType.CIF,
                       status=FormStatus.APPROVED, submitted_at=t),
        FormSubmission(candidate_id=emp.id, form_type=FormType.DOCUMENT_COLLECTION,
                       status=FormStatus.SUBMITTED, submitted_at=t + timedelta(days=2)),
    ])
    db.commit()
    labels = {r.email: r.stage_label for r in hr.list_candidates(db, staff)}
    assert labels == {"c@example.com": "Consultant Form Submitted",
                      "e@example.com": "Document Collection Submitted",
                      "n@example.com": "Invited"}


def test_full_time_consultant_must_fill_bank_details(db, staff):
    from app.routers import candidate as cand_router
    c = _consultant(db, staff)
    c.consultant_type = "FULLTIME"
    c.stage = CandidateStage.APPROVED_FOR_BGV
    db.add(FormSubmission(candidate_id=c.id, form_type=FormType.CIF, status=FormStatus.APPROVED))
    db.commit()
    form = {"full_name": "C", "email": "c@example.com", "contact_number": "9999999999",
            "date_of_birth": "01/02/1990", "blood_group": "O+"}
    with pytest.raises(HTTPException) as e:
        cand_router._submit_ondemand(form, db, c)
    assert "bank_account_number" in e.value.detail and "bank_ifsc_code" in e.value.detail
