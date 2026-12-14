"""The Declaration lives inside Document Collection: each key document is
either uploaded ("have_*" = Yes) or promised by a date (No). The answers go to
declaration_details, which the Zoho New Joiner Documents Track push reads."""
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models import Candidate, CandidateStage, CandidateType, DeclarationDetails
from app.routers.candidate import _save_pending_answers
from app.services import declaration_pdf, zoho_push


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _candidate(db, ctype=CandidateType.EXPERIENCED):
    c = Candidate(name="Asha", email="asha@example.com", password_hash="x",
                  stage=CandidateStage.APPROVED_FOR_BGV, candidate_type=ctype)
    db.add(c)
    db.commit()
    return c


FUTURE = (datetime.now() + timedelta(days=30)).strftime("%d/%m/%Y")
PAST = (datetime.now() - timedelta(days=3)).strftime("%d/%m/%Y")
ALL_YES = {"have_semester_marksheets": "Yes", "have_consolidated_provisional": "Yes",
           "have_degree_certificate": "Yes", "have_pan_card": "Yes",
           "have_relieving_experience": "Yes"}


def _have_all(_key):
    return True


def _have_none(_key):
    return False


def test_all_uploaded_records_no_pending(db):
    c = _candidate(db)
    _save_pending_answers(dict(ALL_YES), db, c, _have_all)
    db.commit()
    d = c.declaration_details
    assert d.pan_card_pending == "No" and d.declaration_accepted is None
    assert not zoho_push.declaration_pending(c)
    assert not zoho_push.declaration_due(c)
    assert declaration_pdf.not_ready_reason(c)    # nothing to declare
    # Every document is on file: Zoho gets "Submitted" rows only.
    payload = zoho_push.declaration_payload(c)
    assert {v for k, v in payload.items() if not k.endswith("_date")} == {"Submitted"}
    assert len(payload) == 10


def test_pending_needs_date_semesters_and_undertaking(db):
    c = _candidate(db)
    form = {**ALL_YES, "have_semester_marksheets": "No", "have_pan_card": "No"}
    with pytest.raises(HTTPException, match="expected date"):
        _save_pending_answers(form, db, c, _have_all)
    form.update(semester_marksheets_expected_date=FUTURE, pan_card_expected_date=FUTURE)
    with pytest.raises(HTTPException, match="semesters"):
        _save_pending_answers(form, db, c, _have_all)
    form["pending_semesters"] = "Sem 7, 8"
    with pytest.raises(HTTPException, match="undertaking"):
        _save_pending_answers(form, db, c, _have_all)
    form["declaration_accepted"] = "Yes"
    _save_pending_answers(form, db, c, _have_all)
    db.commit()

    d = c.declaration_details
    assert (d.semester_marksheets_pending, d.pan_card_pending) == ("Yes", "Yes")
    assert d.degree_certificate_pending == "No" and d.pending_semesters == "Sem 7, 8"
    assert zoho_push.declaration_due(c) and declaration_pdf.not_ready_reason(c) is None
    payload = zoho_push.declaration_payload(c)
    assert payload["pan_card"] == "Required"
    assert payload["individual_semester_mark_stateme"] == "Required"
    assert payload["degree_certific"] == "Submitted"
    assert payload["pan_card_submission_date"] == zoho_push._zoho_date(FUTURE)
    assert declaration_pdf.build(c)[:4] == b"%PDF"


def test_yes_without_file_and_past_date_rejected(db):
    c = _candidate(db)
    with pytest.raises(HTTPException, match="Upload the documents"):
        _save_pending_answers(dict(ALL_YES), db, c, _have_none)
    form = {**ALL_YES, "have_pan_card": "No", "pan_card_expected_date": PAST,
            "declaration_accepted": "Yes"}
    with pytest.raises(HTTPException, match="past"):
        _save_pending_answers(form, db, c, _have_all)



def test_pending_documents_are_optional(db):
    c = _candidate(db)
    _save_pending_answers({}, db, c, _have_none)     # nothing uploaded, nothing pending
    db.commit()
    d = c.declaration_details
    assert d.pan_card_pending is None and d.declaration_accepted is None


def test_blank_answer_with_file_on_record_counts_as_uploaded(db):
    c = _candidate(db)
    _save_pending_answers({}, db, c, _have_all)
    db.commit()
    assert c.declaration_details.pan_card_pending == "No"


def test_fresher_gets_relieving_letter_question_like_permanent(db):
    c = _candidate(db, CandidateType.FRESHER)
    form = {**ALL_YES, "have_relieving_experience": "No",
            "relieving_experience_expected_date": FUTURE, "declaration_accepted": "Yes"}
    _save_pending_answers(form, db, c, _have_all)
    db.commit()
    assert c.declaration_details.relieving_experience_pending == "Yes"
    assert zoho_push.declaration_payload(c)["relieving_letter"] == "Required"


def test_old_declaration_rows_still_push(db):
    """A Declaration submitted on the retired form (unticked = blank) still works."""
    c = _candidate(db)
    db.add(DeclarationDetails(candidate_id=c.id, degree_certificate_pending="Yes",
                              degree_certificate_expected_date=FUTURE))
    db.commit()
    db.refresh(c)
    assert zoho_push.declaration_payload(c) == {
        "degree_certific": "Required",
        "degree_certificate_submission_date": zoho_push._zoho_date(FUTURE)}


def test_full_time_consultant_pending_docs_reach_declaration(db, monkeypatch):
    """Full Time Consultants fill the same Document Collection form, so
    Publish Documents writes their pending documents to the Declaration too."""
    from app.models import FormStatus, FormSubmission, FormType
    from app.routers import hr

    c = Candidate(name="Ravi", email="ravi@example.com", password_hash="x",
                  stage=CandidateStage.APPROVED_FOR_BGV, candidate_type=CandidateType.ONDEMAND,
                  consultant_type="FULLTIME")
    db.add(c)
    db.flush()
    db.add(FormSubmission(candidate_id=c.id, form_type=FormType.CIF, status=FormStatus.APPROVED))
    db.commit()
    db.refresh(c)
    assert c.consultant_with_cif and c.doc_variant == "EXPERIENCED"

    _save_pending_answers({**ALL_YES, "have_relieving_experience": "No",
                           "relieving_experience_expected_date": FUTURE,
                           "declaration_accepted": "Yes"}, db, c, _have_all)
    db.commit()

    sent = {}
    monkeypatch.setattr(zoho_push, "push_declaration", lambda cand, actor: sent.setdefault(
        "payload", zoho_push.declaration_payload(cand)) and {
            "record_id": "99", "form": "Referral_Bonus", "status": "SYNCED",
            "created": True, "employee_linked": False})
    monkeypatch.setattr(hr, "_record_zoho_push", lambda *a, **k: None)
    note, result = hr._push_declaration_after_documents(db, c, None, None)
    assert result and result["record_id"] == "99" and c.zoho_decl_record_id == "99"
    assert sent["payload"]["relieving_letter"] == "Required"
    assert "New Joiner Documents Track" in note
