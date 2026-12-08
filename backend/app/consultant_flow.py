"""Which forms a Consultant gets, by consultant type.

Full Time Consultants (models.CIF_CONSULTANT_TYPES) fill the CIF, then
Document Collection, then the Consultant form; every other type fills only
the Consultant form. The forms are set up while the candidate is still at
INVITED (nothing submitted); after that the flow is fixed.
"""
from sqlalchemy.orm import Session

from app.models import (CIF_CONSULTANT_TYPES, Candidate, CandidateStage, CandidateType,
                        FormStatus, FormSubmission, FormType)


def arrange(db: Session, candidate: Candidate, switching: bool = False) -> bool:
    """Open the first form this consultant type fills and hold back the
    other. Only while INVITED. `switching`: HR just changed the type, so a
    first form withdrawn earlier opens again. Returns whether anything changed."""
    if (candidate.candidate_type != CandidateType.ONDEMAND
            or candidate.stage != CandidateStage.INVITED):
        return False
    subs = {s.form_type: s for s in db.query(FormSubmission).filter(
        FormSubmission.candidate_id == candidate.id).all()}
    od, cif = subs.get(FormType.ONDEMAND), subs.get(FormType.CIF)
    changed = False
    if candidate.consultant_type in CIF_CONSULTANT_TYPES:
        # The CIF opens now; the Consultant form waits for the documents.
        if od and od.status == FormStatus.PENDING:
            od.status, changed = FormStatus.LOCKED, True
        if cif is None:
            db.add(FormSubmission(candidate_id=candidate.id, form_type=FormType.CIF,
                                  status=FormStatus.PENDING))
            changed = True
        elif switching and cif.status == FormStatus.LOCKED:
            cif.status, changed = FormStatus.PENDING, True
    else:
        if cif and cif.status == FormStatus.PENDING:
            cif.status, changed = FormStatus.LOCKED, True
        if od is None:
            db.add(FormSubmission(candidate_id=candidate.id, form_type=FormType.ONDEMAND,
                                  status=FormStatus.PENDING))
            changed = True
        elif switching and od.status == FormStatus.LOCKED:
            od.status, changed = FormStatus.PENDING, True
    return changed


def sync(db: Session, candidate: Candidate) -> None:
    """Fix up a Full Time consultant whose type was set before this flow
    existed (Consultant form open, no CIF). Called when the HR page or the
    candidate's portal loads them."""
    if (candidate.candidate_type == CandidateType.ONDEMAND
            and candidate.consultant_type in CIF_CONSULTANT_TYPES
            and arrange(db, candidate)):
        db.commit()
        db.refresh(candidate)
