import os
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from uuid import uuid4
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.database import get_db
from app.deps import get_current_staff, get_current_staff_allow_reset
from app import edit_access
from app import declaration_links, referee_links, scope, staff_service
from app import date_format
from app.date_format import normalize_field
from app.form_definitions import (BGV_FIELDS, BGV_FILE_FIELDS, BGV_TABLE_SECTIONS,
                                    CIF_FIELDS, CIF_FILE_FIELDS, DECLARATION_FIELDS,
                                    DECLARATION_FILE_FIELDS, DOC_FIELDS,
                                    DOC_FILE_FIELDS, ONDEMAND_FIELDS,
                                    CONSULTANT_TYPES, DEFAULT_CONSULTANT_TYPE,
                                    ONDEMAND_FILE_FIELDS, PROFILE_FIELDS, REF_CHECK_FIELDS,
                                    REF_CHECK_FILE_FIELDS)
from app import consultant_flow
from app.stage_labels import stage_label
from app.models import (
    BGVAddressHistory,
    BGVDetails,
    BGVEducationCheck,
    BGVEmploymentCheck,
    BGVGap,
    BGVReferenceCheck,
    Candidate,
    CandidateProfile,
    CandidateStage,
    CandidateType,
    CIF_CONSULTANT_TYPES,
    CIFDetails,
    DeclarationDetails,
    DocCollectionDetails,
    Document,
    DocumentSnapshot,
    EditPermissionStatus,
    EducationDetail,
    EmploymentDetail,
    FieldEditLog,
    FieldEditPermission,
    FormDraft,
    FormDraftDocument,
    FormStatus,
    FormSubmission,
    FormType,
    HRUser,
    OnDemandDetails,
    ReferenceCheckDetails,
    ReferenceDetail,
    ZohoPushRecord,
)
from app.schemas import (
    AuditEntryOut,
    AuditFileOut,
    CandidateDetailOut,
    CandidateIdentityUpdate,
    ChangeSetRequest,
    DocumentOut,
    DocumentsPushRequest,
    CandidateListItem,
    DecisionRequest,
    EditPermissionOut,
    GrantEditAccessRequest,
    InviteCandidateRequest,
    InviteCandidateResponse,
    ReviewSubmissionRequest,
    RevokeEditAccessRequest,
)
from app.security import (decrypt_password, encrypt_password, generate_invite_token,
                            generate_temp_password, hash_password)
from app.agents import doc_validator
from app.services import zoho_oauth, zoho_push
from app.utils.file_storage import save_upload, snapshot_document, upload_path

router = APIRouter(prefix="/hr", tags=["hr"])


@router.get("/me")
def me(current: HRUser = Depends(get_current_staff_allow_reset)):
    return {"id": current.id, "name": current.name, "email": current.email,
            "role": current.role, "manager_id": current.manager_id,
            "must_reset_password": current.must_reset_password}


@router.get("/assignable-staff")
def assignable_staff(db: Session = Depends(get_db), current: HRUser = Depends(get_current_staff)):
    """Who the caller may make the owner of a candidate: themselves for an
    HR Executive, their team for a Manager, anyone below the Master Admin for
    the Super Admin, anyone for the Master Admin."""
    return [{"id": u.id, "name": u.name, "role": u.role, "manager_id": u.manager_id}
            for u in scope.assignable_staff(db, current)]


def _owner_columns(db: Session, candidates: list) -> dict[int, dict]:
    """Owner and Manager names for a list of candidates, in two queries."""
    owner_ids = {c.assigned_hr_id for c in candidates if c.assigned_hr_id}
    if not owner_ids:
        return {}
    owners = {u.id: u for u in db.query(HRUser).filter(HRUser.id.in_(owner_ids)).all()}
    manager_ids = {u.manager_id for u in owners.values() if u.manager_id} - set(owners)
    managers = ({u.id: u for u in db.query(HRUser).filter(HRUser.id.in_(manager_ids)).all()}
                if manager_ids else {})
    managers.update(owners)
    out = {}
    for oid, owner in owners.items():
        if owner.role == "MANAGER":
            mgr = owner
        else:
            mgr = managers.get(owner.manager_id) if owner.manager_id else None
        out[oid] = {"assigned_hr_id": owner.id, "assigned_hr_name": owner.name,
                    "assigned_hr_role": owner.role,
                    "manager_id": mgr.id if mgr else None,
                    "manager_name": mgr.name if mgr else None}
    return out


def _candidate_login_url(candidate: Candidate) -> str:
    """One-click link: the token signs the candidate in and drops them into
    whichever form is pending, so the same link works at every stage.
    Falls back to a pre-filled login page for candidates issued before
    one-click links existed."""
    if candidate.invite_token:
        return (f"{settings.PORTAL_BASE_URL}/index.html"
                f"?token={candidate.invite_token}&next=form")
    return (f"{settings.PORTAL_BASE_URL}/index.html"
            f"?role=candidate&email={quote(candidate.email)}&next=form")


def _login_page_url() -> str:
    """Plain login page, for candidates who sign in with ID + password."""
    return f"{settings.PORTAL_BASE_URL}/index.html?role=candidate"


def _link_expiry(candidate: Candidate) -> Optional[datetime]:
    """Expiry of the one-click link (None for legacy no-token candidates).
    SQLite hands back naive datetimes; they were written as UTC."""
    exp = candidate.invite_token_expires_at if candidate.invite_token else None
    if exp is not None and exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return exp


def _issue_invite_token(candidate: Candidate) -> None:
    """(Re)issue the candidate's one-click link token. Replacing it instantly
    invalidates any link previously sent out."""
    candidate.invite_token = generate_invite_token()
    candidate.invite_token_expires_at = (
        datetime.now(timezone.utc) + timedelta(days=settings.INVITE_LINK_EXPIRY_DAYS)
    )


def _document_out(doc: Document) -> DocumentOut:
    """Flag documents whose file is no longer on disk so the review checklist
    doesn't claim a document is present when it cannot be opened."""
    return DocumentOut(
        id=doc.id, form_type=doc.form_type.value, field_key=doc.field_key,
        original_filename=doc.original_filename, content_type=doc.content_type,
        file_available=os.path.isfile(upload_path(doc.stored_filename)),
        uploaded_at=doc.uploaded_at,
        ai_status=doc.ai_status, ai_doc_type=doc.ai_doc_type,
        ai_confidence=doc.ai_confidence, ai_id_match=doc.ai_id_match, ai_note=doc.ai_note,
    )


def _reject_invalid_dates(*groups) -> None:
    """Refuse an edit carrying a date we cannot read — same rule the candidate
    forms enforce, so HR cannot introduce what the candidate is stopped from
    entering."""
    bad: list[str] = []
    for values in groups:
        bad.extend(date_format.invalid_labels(values))
    if bad:
        unique = list(dict.fromkeys(bad))
        raise HTTPException(status_code=400, detail=(
            f"Enter {', '.join(unique)} as DD/MM/YYYY, e.g. 15/08/1998."))


def _clean_reason(reason: str | None) -> str | None:
    """Blank-only reasons are noise in an audit trail — store nothing instead."""
    reason = (reason or "").strip()
    return reason or None


def _row_dict(obj, columns: list[str], include_id: bool = True) -> dict:
    data = {c: getattr(obj, c) for c in columns}
    if include_id:
        data["id"] = obj.id
    return data


# ---------------------------------------------------------------------------
# Inviting candidates -> creates their portal login and assigns the CIF form
# ---------------------------------------------------------------------------

@router.post("/candidates", response_model=InviteCandidateResponse)
def invite_candidate(payload: InviteCandidateRequest, db: Session = Depends(get_db),
                      current: HRUser = Depends(get_current_staff)):
    if db.query(Candidate).filter(Candidate.email == payload.email).first():
        raise HTTPException(status_code=400, detail="A candidate with this email already exists")

    # Ownership: the caller, unless a Manager (or the Super Admin) hands the
    # candidate to someone in their scope at invite time.
    owner = current
    if payload.assigned_hr_id and payload.assigned_hr_id != current.id:
        owner = next((u for u in scope.assignable_staff(db, current)
                      if u.id == payload.assigned_hr_id), None)
        if owner is None:
            raise HTTPException(status_code=400,
                                 detail="You can only assign candidates to active employees in your team")

    temp_password = generate_temp_password()
    candidate = Candidate(
        name=payload.name,
        email=payload.email,
        password_hash=hash_password(temp_password),
        temp_password_enc=encrypt_password(temp_password),
        must_reset_password=False,
        stage=CandidateStage.INVITED,
        candidate_type=(CandidateType(payload.candidate_type)
                         if payload.candidate_type in CandidateType.__members__
                         else CandidateType.EXPERIENCED),
        created_by_hr_id=current.id,
        assigned_hr_id=owner.id,
    )
    _issue_invite_token(candidate)
    db.add(candidate)
    db.flush()
    kind = {CandidateType.FRESHER: "Fresher / Trainee",
            CandidateType.ONDEMAND: "Consultant"}.get(candidate.candidate_type, "Permanent")
    staff_service.audit(db, current, "CANDIDATE_INVITED", target_type="CANDIDATE", target=candidate,
                        detail=f"Invited {candidate.email} as {kind}"
                               + (f", assigned to {owner.name}" if owner.id != current.id else ""),
                        team_manager_id=staff_service.team_of(owner))

    db.add(CandidateProfile(candidate_id=candidate.id, full_name=payload.name, email=payload.email))
    # On-Demand Consultants fill one form of their own instead of the CIF.
    first_form = (FormType.ONDEMAND if candidate.candidate_type == CandidateType.ONDEMAND
                  else FormType.CIF)
    db.add(FormSubmission(candidate_id=candidate.id, form_type=first_form, status=FormStatus.PENDING))
    try:
        db.commit()
    except IntegrityError:
        # Two invites for the same email racing past the check above: the
        # unique constraint wins — report it as the duplicate it is, not a 500.
        db.rollback()
        raise HTTPException(status_code=400, detail="A candidate with this email already exists")

    # Demo note: credentials are handed back to HR to send manually.
    # Wire up SMTP in .env and send here for a live flow.
    return InviteCandidateResponse(candidate_id=candidate.id, email=candidate.email,
                                    temp_password=temp_password,
                                    login_url=_candidate_login_url(candidate),
                                    login_page_url=_login_page_url(),
                                    login_link_expires_at=_link_expiry(candidate))


@router.get("/field-mappings")
def field_mappings(refresh: bool = False, current: HRUser = Depends(get_current_staff)):
    """What the cross-form mapping agent decided, and how. Pass refresh=true to
    re-run it (e.g. after changing a form's fields)."""
    from app.agents import prefill as prefill_agent
    from app.config import settings as cfg
    data = prefill_agent.mappings(refresh=refresh)
    return {
        "ai_enabled": cfg.AI_MAPPING_ENABLED,
        "model": cfg.AZURE_OPENAI_DEPLOYMENT or None,
        "min_confidence": cfg.AI_MAPPING_MIN_CONFIDENCE,
        "mappings": data,
    }


@router.get("/candidates/{candidate_id}/insights")
def candidate_insights(candidate_id: int, db: Session = Depends(get_db),
                        current: HRUser = Depends(get_current_staff)):
    """AI summary + anomaly flags for one candidate's CIF submission.
    Computed live on each call (candidate data changes; unlike the field
    mapper, there is nothing static here worth caching)."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    if not candidate.cif_details:
        raise HTTPException(status_code=400, detail="Candidate has not submitted the CIF yet")

    from app.agents import insights as insights_agent
    return insights_agent.generate(db, candidate_id)


@router.get("/candidates/{candidate_id}/reference-email-ai")
def reference_email_ai(candidate_id: int, db: Session = Depends(get_db),
                        current: HRUser = Depends(get_current_staff)):
    """LLM reading of the candidate's "Message to Hiring Team": a note to add
    to each reference's mail and a private note for HR. Falls back to nothing
    (the standard template) when the message is empty or AI is unavailable."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    if not candidate.ref_check_details:
        raise HTTPException(status_code=400,
                             detail="The candidate has not submitted the Reference Check form yet")
    from app.agents import reference_email
    return reference_email.generate(candidate.ref_check_details)


@router.get("/candidates/{candidate_id}/cif/pdf")
def cif_pdf(candidate_id: int, db: Session = Depends(get_db),
            current: HRUser = Depends(get_current_staff)):
    """Candidate Details (CIF) — profile, CIF answers and row tables — as a PDF."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    from app.services import cif_pdf as cif_pdf_service
    reason = cif_pdf_service.not_ready_reason(candidate)
    if reason:
        raise HTTPException(status_code=400, detail=reason)
    pdf = cif_pdf_service.build(candidate)
    safe = "".join(ch if ch.isalnum() else "_" for ch in (candidate.name or "candidate")).strip("_")
    filename = f"CIF_{safe or candidate.id}.pdf"
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/candidates/{candidate_id}/document-collection/pdf")
def document_collection_pdf(candidate_id: int, db: Session = Depends(get_db),
                            current: HRUser = Depends(get_current_staff)):
    """Document Collection checklist plus every uploaded file, as one PDF."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    from app.services import doc_pdf
    reason = doc_pdf.not_ready_reason(candidate)
    if reason:
        raise HTTPException(status_code=400, detail=reason)
    pdf = doc_pdf.build(candidate)
    safe = "".join(ch if ch.isalnum() else "_" for ch in (candidate.name or "candidate")).strip("_")
    filename = f"Document_Collection_{safe or candidate.id}.pdf"
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/candidates/{candidate_id}/reference-check/pdf")
def reference_check_pdf(candidate_id: int, db: Session = Depends(get_db),
                        current: HRUser = Depends(get_current_staff)):
    """Reference Check form plus each referee's feedback, as a styled PDF."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    from app.services import reference_pdf
    reason = reference_pdf.not_ready_reason(candidate)
    if reason:
        raise HTTPException(status_code=400, detail=reason)
    pdf = reference_pdf.build(candidate)
    safe = "".join(ch if ch.isalnum() else "_" for ch in (candidate.name or "candidate")).strip("_")
    filename = f"Referee_Check_{safe or candidate.id}.pdf"
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _pdf_name(candidate: Candidate) -> str:
    """The candidate's name as it can sit in a download filename (ASCII,
    single spaces), or their id when nothing usable is left."""
    name = "".join(ch if ch.isascii() and ch.isalnum() else " " for ch in (candidate.name or ""))
    return " ".join(name.split()) or str(candidate.id)


@router.get("/candidates/{candidate_id}/declaration/pdf")
def declaration_pdf(candidate_id: int, db: Session = Depends(get_db),
                    current: HRUser = Depends(get_current_staff)):
    """The candidate's Declaration, laid out like the LevelShift template."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    from app.services import declaration_pdf as declaration_service
    reason = declaration_service.not_ready_reason(candidate)
    if reason:
        raise HTTPException(status_code=400, detail=reason)
    pdf = declaration_service.build(candidate)
    filename = f"Declaration Form for Pending Documents - {_pdf_name(candidate)}.pdf"
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/candidates/{candidate_id}/ondemand/pdf")
def ondemand_pdf(candidate_id: int, db: Session = Depends(get_db),
                 current: HRUser = Depends(get_current_staff)):
    """Consultant form plus its Aadhaar, PAN and photo, as one PDF."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    from app.services import ondemand_pdf as ondemand_service
    reason = ondemand_service.not_ready_reason(candidate)
    if reason:
        raise HTTPException(status_code=400, detail=reason)
    pdf = ondemand_service.build(candidate)
    filename = f"Consultant Form - {_pdf_name(candidate)}.pdf"
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.post("/candidates/{candidate_id}/documents/recheck")
def recheck_documents(candidate_id: int, only_unchecked: bool = False,
                      db: Session = Depends(get_db),
                      current: HRUser = Depends(get_current_staff)):
    """Run the document check over everything this candidate has on record.

    Uploads are checked as they arrive, so this exists for files that predate
    the check, for after the scoring rules have been tuned, and for when HR
    simply wants a fresh look. Verdicts are recorded; nothing is refused."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    if not doc_validator.enabled():
        raise HTTPException(status_code=400, detail="The document check is switched off "
                                                    "or OCR is not installed on the server.")
    profile = doc_validator.profile_dict(candidate.profile)
    docs = db.query(Document).filter(Document.candidate_id == candidate_id).all()
    checked = skipped = 0
    for doc in docs:
        if only_unchecked and doc.ai_status:
            skipped += 1
            continue
        path = upload_path(doc.stored_filename)
        if not os.path.isfile(path):
            skipped += 1
            continue
        verdict = doc_validator.validate_path(path, doc.content_type, doc.original_filename,
                                              doc.field_key, profile)
        doc_validator.apply_to(doc, verdict)
        checked += 1
    db.commit()
    return {"detail": f"{checked} document(s) checked" + (f", {skipped} skipped" if skipped else ""),
            "checked": checked, "skipped": skipped}


@router.get("/candidates", response_model=list[CandidateListItem])
def list_candidates(db: Session = Depends(get_db), current: HRUser = Depends(get_current_staff)):
    """Only what the caller may see: own candidates for an HR Executive, the
    team's for a Manager, everyone's for the Super Admin."""
    rows = (scope.filter_candidates(db.query(Candidate), db, current)
              .order_by(Candidate.created_at.desc()).all())
    owners = _owner_columns(db, rows)
    # One query for every row's Document Collection status, so the list can
    # filter "docs submitted – awaiting review" without loading submissions.
    doc_status = dict(db.query(FormSubmission.candidate_id, FormSubmission.status).filter(
        FormSubmission.candidate_id.in_([c.id for c in rows]),
        FormSubmission.form_type == FormType.DOCUMENT_COLLECTION).all()) if rows else {}
    # One query for every row's submitted forms: the badge names the last one.
    submitted: dict[int, list] = {}
    if rows:
        for cid, ftype, fstatus, at in db.query(
                FormSubmission.candidate_id, FormSubmission.form_type,
                FormSubmission.status, FormSubmission.submitted_at).filter(
                FormSubmission.candidate_id.in_([c.id for c in rows]),
                FormSubmission.submitted_at.isnot(None)).all():
            submitted.setdefault(cid, []).append((ftype, fstatus, at))
    return [CandidateListItem(id=c.id, name=c.name, email=c.email, stage=c.stage.value,
                              candidate_type=c.candidate_type.value, created_at=c.created_at,
                              stage_label=stage_label(c.stage, submitted.get(c.id, [])),
                              doc_status=doc_status[c.id].value if c.id in doc_status else None,
                              **owners.get(c.assigned_hr_id, {}))
            for c in rows]


@router.get("/candidates/{candidate_id}", response_model=CandidateDetailOut)
def get_candidate(candidate_id: int, db: Session = Depends(get_db), current: HRUser = Depends(get_current_staff)):
    candidate = (
        db.query(Candidate)
        .options(
            joinedload(Candidate.profile), joinedload(Candidate.submissions),
            joinedload(Candidate.documents), joinedload(Candidate.cif_details),
            joinedload(Candidate.bgv_details), joinedload(Candidate.doc_details),
            joinedload(Candidate.ref_check_details), joinedload(Candidate.referee_feedback),
            joinedload(Candidate.declaration_details),
            joinedload(Candidate.ondemand_details),
            joinedload(Candidate.education), joinedload(Candidate.employment),
            joinedload(Candidate.references),
            joinedload(Candidate.bgv_addresses), joinedload(Candidate.bgv_education),
            joinedload(Candidate.bgv_employment), joinedload(Candidate.bgv_references),
            joinedload(Candidate.bgv_gaps),
        )
        .filter(Candidate.id == candidate_id)
        .first()
    )
    scope.check(db, candidate, current)
    consultant_flow.sync(db, candidate)   # Full Time set before the CIF-first flow
    owner = _owner_columns(db, [candidate]).get(candidate.assigned_hr_id, {})

    from app.form_definitions import EDUCATION_COLUMNS, EMPLOYMENT_COLUMNS, REFERENCE_COLUMNS

    return CandidateDetailOut(
        id=candidate.id,
        name=candidate.name,
        email=candidate.email,
        stage=candidate.stage.value,
        candidate_type=candidate.candidate_type.value,
        consultant_type=((candidate.consultant_type or DEFAULT_CONSULTANT_TYPE)
                         if candidate.candidate_type == CandidateType.ONDEMAND else None),
        stage_label=stage_label(candidate.stage, [(s.form_type, s.status, s.submitted_at)
                                                  for s in candidate.visible_submissions]),
        rejection_reason=candidate.rejection_reason,
        assigned_hr_id=owner.get("assigned_hr_id"),
        assigned_hr_name=owner.get("assigned_hr_name"),
        temp_password=decrypt_password(candidate.temp_password_enc),
        login_url=_candidate_login_url(candidate),
        declaration_url=declaration_links.form_url(candidate),
        declaration_link_expires_at=declaration_links.expires_at(candidate),
        login_page_url=_login_page_url(),
        login_link_expires_at=_link_expiry(candidate),
        profile=candidate.profile,
        submissions=candidate.visible_submissions,
        documents=[_document_out(d) for d in candidate.documents],
        cif_details=_row_dict(candidate.cif_details, CIF_FIELDS, include_id=False) if candidate.cif_details else None,
        bgv_details=_row_dict(candidate.bgv_details, BGV_FIELDS, include_id=False) if candidate.bgv_details else None,
        doc_details=_row_dict(candidate.doc_details, DOC_FIELDS, include_id=False) if candidate.doc_details else None,
        ref_check_details=(_row_dict(candidate.ref_check_details, REF_CHECK_FIELDS, include_id=False)
                           if candidate.ref_check_details else None),
        declaration_details=(_row_dict(candidate.declaration_details, DECLARATION_FIELDS,
                                       include_id=False)
                             if candidate.declaration_details else None),
        ondemand_details=(_row_dict(candidate.ondemand_details, ONDEMAND_FIELDS, include_id=False)
                          if candidate.ondemand_details else None),
        referee_feedback=referee_links.feedback_for_hr(candidate),
        education={
            section: [_row_dict(e, EDUCATION_COLUMNS) for e in candidate.education if e.section == section]
            for section in ("UG_PG", "12TH", "10TH")
        },
        employment=[_row_dict(e, EMPLOYMENT_COLUMNS) for e in candidate.employment],
        references=[_row_dict(r, REFERENCE_COLUMNS) for r in candidate.references],
        bgv_tables={
            key: [_row_dict(r, cols) for r in getattr(candidate, attr)]
            for key, (attr, cols) in BGV_TABLE_SECTIONS.items()
        },
        zoho_record_id=candidate.zoho_record_id,
        zoho_status=candidate.zoho_status,
        zoho_synced_at=candidate.zoho_synced_at,
        zoho_last_error=candidate.zoho_last_error,
        zoho_cand_record_id=candidate.zoho_cand_record_id,
        zoho_cand_status=candidate.zoho_cand_status,
        zoho_cand_synced_at=candidate.zoho_cand_synced_at,
        zoho_cand_last_error=candidate.zoho_cand_last_error,
        zoho_ref_record_id=candidate.zoho_ref_record_id,
        zoho_ref_status=candidate.zoho_ref_status,
        zoho_ref_synced_at=candidate.zoho_ref_synced_at,
        zoho_ref_last_error=candidate.zoho_ref_last_error,
        zoho_decl_record_id=candidate.zoho_decl_record_id,
        zoho_decl_status=candidate.zoho_decl_status,
        zoho_decl_synced_at=candidate.zoho_decl_synced_at,
        zoho_decl_last_error=candidate.zoho_decl_last_error,
        zoho_od_record_id=candidate.zoho_od_record_id,
        zoho_od_status=candidate.zoho_od_status,
        zoho_od_synced_at=candidate.zoho_od_synced_at,
        zoho_od_last_error=candidate.zoho_od_last_error,
        zoho_od_pre_record_id=candidate.zoho_od_pre_record_id,
        zoho_od_pre_induction_id=candidate.zoho_od_pre_induction_id,
        zoho_doc_record_id=candidate.zoho_doc_record_id,
        zoho_doc_form=candidate.zoho_doc_form,
        zoho_doc_status=candidate.zoho_doc_status,
        zoho_doc_synced_at=candidate.zoho_doc_synced_at,
        zoho_doc_last_error=candidate.zoho_doc_last_error,
    )


@router.post("/candidates/{candidate_id}/regenerate-link")
def regenerate_invite_link(candidate_id: int, db: Session = Depends(get_db),
                            current: HRUser = Depends(get_current_staff)):
    """Issue a fresh one-click link, immediately invalidating the previous one.
    Use this if a link was sent to the wrong person or has expired."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    declaration_links.detach(candidate)   # the Declaration links are renewed on their own
    _issue_invite_token(candidate)
    db.add(FieldEditLog(candidate_id=candidate_id, form_type="ACCOUNT", field_name="invite_token",
                         old_value="(previous link revoked)", new_value="(new link issued)",
                         action="EDIT", edited_by_hr_id=current.id))
    db.commit()
    return {"detail": "New link issued. The previous link no longer works.",
            "login_url": _candidate_login_url(candidate),
            "login_link_expires_at": _link_expiry(candidate)}


@router.post("/candidates/{candidate_id}/identity")
def update_candidate_identity(candidate_id: int, payload: CandidateIdentityUpdate,
                              db: Session = Depends(get_db),
                              current: HRUser = Depends(get_current_staff)):
    """Correct a candidate's name and/or email. The email is their Login ID:
    the password and login link keep working, but they sign in with the new
    email from now on. Records already pushed to Zoho are not changed."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    name = " ".join(payload.name.split())
    email = str(payload.email).strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name cannot be empty.")
    if len(name) > 150:
        raise HTTPException(status_code=400, detail="Name is too long (150 characters max).")
    if email.lower() != (candidate.email or "").lower():
        clash = (db.query(Candidate.id)
                 .filter(func.lower(Candidate.email) == email.lower(), Candidate.id != candidate.id)
                 .first())
        if clash:
            raise HTTPException(status_code=400,
                                detail="Another candidate already uses this email.")

    changes = [(f, old, new) for f, old, new in (("name", candidate.name, name),
                                                 ("email", candidate.email, email))
               if old != new]
    if not changes:
        return {"detail": "Nothing changed.", "name": candidate.name, "email": candidate.email}
    for field, old, new in changes:
        setattr(candidate, field, new)
        db.add(FieldEditLog(candidate_id=candidate_id, form_type="ACCOUNT", field_name=field,
                            old_value=old, new_value=new, action="EDIT",
                            edited_by_hr_id=current.id))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail="Another candidate already uses this email.")
    detail = "Saved."
    if any(f == "email" for f, _, _ in changes):
        detail = (f"Saved. The candidate now signs in with {email}. "
                  "Records already in Zoho keep the old email; update them in Zoho if needed.")
    return {"detail": detail, "name": candidate.name, "email": candidate.email}


@router.post("/candidates/{candidate_id}/consultant-type")
def set_consultant_type(candidate_id: int, payload: dict, db: Session = Depends(get_db),
                        current: HRUser = Depends(get_current_staff)):
    """Set a Consultant's sub-type (Corp to Corp / Full Time / On Demand)."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    if candidate.candidate_type != CandidateType.ONDEMAND:
        raise HTTPException(status_code=400, detail="Only Consultants have a consultant type.")
    new = str(payload.get("consultant_type") or "")
    if new not in CONSULTANT_TYPES:
        raise HTTPException(status_code=400, detail="Unknown consultant type.")
    old = candidate.consultant_type or DEFAULT_CONSULTANT_TYPE
    flow_changes = (old in CIF_CONSULTANT_TYPES) != (new in CIF_CONSULTANT_TYPES)
    if new != old and flow_changes:
        # Full Time runs CIF -> Document Collection -> Consultant form, the
        # others the Consultant form alone. Switching between them is only
        # safe before the candidate has submitted anything.
        if candidate.stage != CandidateStage.INVITED:
            raise HTTPException(
                status_code=400,
                detail=f"The candidate has already submitted their first form, so the type "
                       f"cannot change between {CONSULTANT_TYPES[old]} and "
                       f"{CONSULTANT_TYPES[new]} any more: their forms differ.")
    if new != old:
        candidate.consultant_type = new
        if flow_changes:
            consultant_flow.arrange(db, candidate, switching=True)
        db.add(FieldEditLog(candidate_id=candidate_id, form_type="ACCOUNT",
                             field_name="consultant_type", old_value=CONSULTANT_TYPES[old],
                             new_value=CONSULTANT_TYPES[new], action="EDIT",
                             edited_by_hr_id=current.id))
        db.commit()
    detail = f"Consultant type set to {CONSULTANT_TYPES[new]}."
    if new != old and flow_changes:
        detail += (" They now fill the CIF first, then Document Collection, then the "
                   "Consultant form." if new in CIF_CONSULTANT_TYPES
                   else " They now fill only the Consultant form.")
    return {"detail": detail, "consultant_type": new}


@router.post("/candidates/{candidate_id}/regenerate-declaration-link")
def regenerate_declaration_link(candidate_id: int, db: Session = Depends(get_db),
                                 current: HRUser = Depends(get_current_staff)):
    """Issue a fresh Declaration link only; the login link is untouched."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    declaration_links.issue(candidate)
    db.add(FieldEditLog(candidate_id=candidate_id, form_type="ACCOUNT",
                         field_name="declaration_link_secret",
                         old_value="(previous link revoked)", new_value="(new link issued)",
                         action="EDIT", edited_by_hr_id=current.id))
    db.commit()
    return {"detail": "New Declaration link issued. The previous one no longer works.",
            "declaration_url": declaration_links.form_url(candidate),
            "declaration_link_expires_at": declaration_links.expires_at(candidate)}


@router.post("/candidates/{candidate_id}/reset-password")
def reset_candidate_password(candidate_id: int, db: Session = Depends(get_db),
                              current: HRUser = Depends(get_current_staff)):
    """Issue a fresh temporary password for a candidate who lost theirs.
    Only the bcrypt hash is stored, so the new password appears exactly once —
    in this response. The previous password stops working immediately."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    temp_password = generate_temp_password()
    candidate.password_hash = hash_password(temp_password)
    candidate.temp_password_enc = encrypt_password(temp_password)
    db.add(FieldEditLog(candidate_id=candidate_id, form_type="ACCOUNT", field_name="password",
                         old_value="(previous password revoked)", new_value="(new password issued)",
                         action="EDIT", edited_by_hr_id=current.id))
    db.commit()
    return {"detail": "New password issued. The previous one no longer works.",
            "temp_password": temp_password}


@router.delete("/candidates/{candidate_id}")
def delete_candidate(candidate_id: int, db: Session = Depends(get_db),
                      current: HRUser = Depends(get_current_staff)):
    """Delete an invitation/candidate entirely: login, forms, uploaded files."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)

    # Snapshots keep replaced files alive for the audit trail, so they have to
    # be swept up here too — the live documents alone no longer cover them.
    snapshots = db.query(DocumentSnapshot).filter(
        DocumentSnapshot.candidate_id == candidate_id).all()
    for stored in {d.stored_filename for d in candidate.documents} | {
            s.stored_filename for s in snapshots}:
        try:
            os.remove(upload_path(stored))
        except OSError:
            pass  # file already gone; still remove the DB rows

    # Tables that reference the candidate without a cascading relationship —
    # the log first, since its rows point at the permissions.
    db.query(FieldEditLog).filter(FieldEditLog.candidate_id == candidate_id).delete()
    db.query(DocumentSnapshot).filter(
        DocumentSnapshot.candidate_id == candidate_id).delete()
    db.query(FieldEditPermission).filter(
        FieldEditPermission.candidate_id == candidate_id).delete()
    db.query(FormDraftDocument).filter(FormDraftDocument.candidate_id == candidate_id).delete()
    db.query(FormDraft).filter(FormDraft.candidate_id == candidate_id).delete()
    # Zoho push history points at the candidate too; without this, any
    # candidate that was ever pushed fails the delete on the foreign key.
    db.query(ZohoPushRecord).filter(ZohoPushRecord.candidate_id == candidate_id).delete()
    # The trail keeps the name and email as text, so it outlives the candidate.
    owner = db.get(HRUser, candidate.assigned_hr_id) if candidate.assigned_hr_id else None
    staff_service.audit(db, current, "CANDIDATE_DELETED", target_type="CANDIDATE", target=candidate,
                        detail=f"Deleted {candidate.email} ({candidate.stage.value.replace('_', ' ').lower()})"
                               + (f", owned by {owner.name}" if owner else ""),
                        team_manager_id=staff_service.team_of(owner))
    db.delete(candidate)  # cascades to profile, submissions, documents, detail tables
    db.commit()
    return {"detail": "Invitation deleted. The candidate can no longer log in."}


# ---------------------------------------------------------------------------
# Edit / delete submitted values (all stored relationally)
# ---------------------------------------------------------------------------

# form key -> (model, one-to-one attr on Candidate, editable columns)
_DETAIL_TABLES = {
    "PROFILE": (CandidateProfile, "profile", set(PROFILE_FIELDS)),
    "CIF": (CIFDetails, "cif_details", set(CIF_FIELDS)),
    "BGV": (BGVDetails, "bgv_details", set(BGV_FIELDS)),
    "DOCUMENT_COLLECTION": (DocCollectionDetails, "doc_details", set(DOC_FIELDS)),
    "REFERENCE_CHECK": (ReferenceCheckDetails, "ref_check_details", set(REF_CHECK_FIELDS)),
    "DECLARATION": (DeclarationDetails, "declaration_details", set(DECLARATION_FIELDS)),
    "ONDEMAND": (OnDemandDetails, "ondemand_details", set(ONDEMAND_FIELDS)),
}


def _get_detail_row(db: Session, form: str, candidate_id: int, field_name: str):
    if form not in _DETAIL_TABLES:
        raise HTTPException(status_code=400, detail="Unknown form")
    model, _, editable = _DETAIL_TABLES[form]
    if field_name not in editable:
        raise HTTPException(status_code=400, detail="Unknown or non-editable field")
    row = db.query(model).filter(model.candidate_id == candidate_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="No submitted data for this form yet")
    return row


@router.post("/candidates/{candidate_id}/changes")
def apply_changes(candidate_id: int, payload: ChangeSetRequest, db: Session = Depends(get_db),
                   current: HRUser = Depends(get_current_staff)):
    """Apply everything one HR save touched — flat fields and repeating-section
    cells alike — as a single audited action.

    All of it lands in one transaction under one change-set id, so a partial
    failure changes nothing and the audit trail shows the save as one entry
    rather than a run of unrelated ones."""
    scope.get_scoped_candidate(db, candidate_id, current)
    if not payload.fields and not payload.rows:
        raise HTTPException(status_code=400, detail="Nothing to change")

    reason = _clean_reason(payload.reason)
    change_set_id = uuid4().hex
    applied = 0

    def log(form_type: str, field_name: str, old_value, new_value, action="EDIT"):
        db.add(FieldEditLog(
            candidate_id=candidate_id, form_type=form_type, field_name=field_name,
            old_value=old_value, new_value=new_value, action=action, reason=reason,
            actor_role="HR", edited_by_hr_id=current.id, change_set_id=change_set_id))

    # Nothing is applied until every date in the batch reads as DD/MM/YYYY —
    # the whole save is one transaction, so a bad value fails all of it.
    _reject_invalid_dates(
        {e.field_name: e.new_value for e in payload.fields},
        *[r.values for r in payload.rows],
    )

    for edit in payload.fields:
        row = _get_detail_row(db, edit.form, candidate_id, edit.field_name)
        old_value = getattr(row, edit.field_name)
        # Normalise before comparing, so retyping a date in another shape
        # doesn't log as a change when the stored value is the same day.
        new_value = normalize_field(edit.field_name, edit.new_value)
        if (old_value or "") == (new_value or ""):
            continue   # unchanged: nothing to record
        setattr(row, edit.field_name, new_value)
        log(edit.form, edit.field_name, old_value, new_value,
            "DELETE" if new_value in (None, "") else "EDIT")
        applied += 1

    for row_edit in payload.rows:
        model = _ROW_TABLES.get(row_edit.table)
        if not model:
            raise HTTPException(status_code=400, detail="Unknown table")
        # Scoped to this candidate: a row id alone must not reach another's data.
        row = db.query(model).filter(model.id == row_edit.row_id,
                                      model.candidate_id == candidate_id).first()
        if not row:
            raise HTTPException(status_code=404, detail="Row not found")
        editable = {c.name for c in model.__table__.columns} - {"id", "candidate_id", "section"}
        unknown = set(row_edit.values) - editable
        if unknown:
            raise HTTPException(status_code=400,
                                 detail=f"Unknown or non-editable field(s): {', '.join(sorted(unknown))}")
        for name, value in row_edit.values.items():
            old_value = getattr(row, name)
            value = normalize_field(name, value)
            if (old_value or "") == (value or ""):
                continue
            setattr(row, name, value)
            log(_row_form_type(row_edit.table), f"{row_edit.table}.{name}", old_value, value)
            applied += 1

    db.commit()
    return {"detail": f"{applied} change(s) saved", "changed": applied,
            "change_set_id": change_set_id}


_ROW_TABLES = {
    "education": EducationDetail,
    "employment": EmploymentDetail,
    "references": ReferenceDetail,
    # BGV verification sections
    "bgv_address_history": BGVAddressHistory,
    "bgv_education_checks": BGVEducationCheck,
    "bgv_employment_checks": BGVEmploymentCheck,
    "bgv_reference_checks": BGVReferenceCheck,
    "bgv_gaps": BGVGap,
}


def _row_form_type(table: str) -> str:
    return "BGV" if table.startswith("bgv_") else "CIF"


@router.delete("/rows/{table}/{row_id}")
def delete_table_row(table: str, row_id: int, db: Session = Depends(get_db),
                      current: HRUser = Depends(get_current_staff)):
    """Delete one entry from a repeating section (education/employment/references)."""
    model = _ROW_TABLES.get(table)
    if not model:
        raise HTTPException(status_code=400, detail="Unknown table")
    row = db.query(model).filter(model.id == row_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Row not found")
    scope.get_scoped_candidate(db, row.candidate_id, current)
    db.add(FieldEditLog(candidate_id=row.candidate_id, form_type="CIF", field_name=f"{table}_row",
                         old_value=str({c.name: getattr(row, c.name) for c in model.__table__.columns}),
                         new_value=None, action="DELETE", edited_by_hr_id=current.id))
    db.delete(row)
    db.commit()
    return {"detail": "Row deleted"}


# ---------------------------------------------------------------------------
# Field-level edit access on a submitted form
#
# The CIF is read-only to the candidate once submitted. When something needs
# correcting later, HR opens the individual field rather than the whole form;
# the candidate's change then has to carry a reason and lands in the audit log.
# ---------------------------------------------------------------------------

def _permission_out(db: Session, perm: FieldEditPermission,
                     hr_names: dict[int, str]) -> EditPermissionOut:
    return EditPermissionOut(
        id=perm.id, form=edit_access.owning_form(perm.form_type),
        form_type=perm.form_type, field_kind=perm.field_kind,
        field_name=perm.field_name, row_table=perm.row_table, row_id=perm.row_id,
        row_label=edit_access.row_label_for(db, perm.candidate_id, perm),
        status=perm.status, hr_note=perm.hr_note,
        granted_by=hr_names.get(perm.granted_by_hr_id),
        granted_at=perm.granted_at, resolved_at=perm.resolved_at,
        current_value=_as_text(edit_access.current_value(db, perm.candidate_id, perm)),
    )


def _as_text(value) -> str | None:
    return None if value is None else str(value)


def _hr_names(db: Session) -> dict[int, str]:
    return {u.id: u.name for u in db.query(HRUser).all()}


@router.get("/candidates/{candidate_id}/edit-access")
def list_edit_access(candidate_id: int, db: Session = Depends(get_db),
                      current: HRUser = Depends(get_current_staff)):
    """What HR may open for this candidate, and what is already open.

    The grantable set covers every column of every form: the one-row detail
    fields, the uploads, and one entry at a time of each repeating section."""
    scope.get_scoped_candidate(db, candidate_id, current)
    hr_names = _hr_names(db)
    permissions = (db.query(FieldEditPermission)
                     .filter(FieldEditPermission.candidate_id == candidate_id)
                     .order_by(FieldEditPermission.granted_at.desc()).all())
    return {
        "submitted": edit_access.submitted_forms(db, candidate_id),
        "grantable": edit_access.grantable_items(db, candidate_id),
        "permissions": [_permission_out(db, p, hr_names) for p in permissions],
    }


@router.post("/candidates/{candidate_id}/edit-access")
def grant_edit_access(candidate_id: int, payload: GrantEditAccessRequest,
                       db: Session = Depends(get_db), current: HRUser = Depends(get_current_staff)):
    """Open one or more individual values for the candidate to correct."""
    scope.get_scoped_candidate(db, candidate_id, current)
    if not payload.grants:
        raise HTTPException(status_code=400, detail="Select at least one field to open")

    submitted = edit_access.submitted_forms(db, candidate_id)
    note = _clean_reason(payload.hr_note)
    already_open = {(p.form_type, p.field_kind, p.field_name, p.row_table, p.row_id)
                     for p in edit_access.active_permissions(db, candidate_id)}
    opened = 0
    for grant in payload.grants:
        edit_access.validate_target(db, candidate_id, grant.form_type, grant.field_kind,
                                     grant.field_name, grant.row_table, grant.row_id)
        form = edit_access.owning_form(grant.form_type)
        if not submitted.get(form):
            raise HTTPException(
                status_code=400,
                detail=f"The candidate has not submitted their "
                        f"{edit_access.form_title(form)} form yet — "
                        "it is still theirs to fill in.")
        key = (grant.form_type, grant.field_kind, grant.field_name,
                grant.row_table, grant.row_id)
        if key in already_open:
            continue   # re-granting an open value would just duplicate the row
        db.add(FieldEditPermission(
            candidate_id=candidate_id, form_type=grant.form_type,
            field_kind=grant.field_kind, field_name=grant.field_name,
            row_table=grant.row_table, row_id=grant.row_id,
            status=EditPermissionStatus.ACTIVE.value, hr_note=note,
            granted_by_hr_id=current.id))
        already_open.add(key)
        opened += 1
    db.commit()
    if not opened:
        return {"detail": "Those fields are already open for the candidate.", "granted": 0}
    return {"detail": f"{opened} field(s) opened for the candidate to edit.", "granted": opened}


@router.post("/candidates/{candidate_id}/edit-access/revoke")
def revoke_edit_access(candidate_id: int, payload: RevokeEditAccessRequest,
                        db: Session = Depends(get_db),
                        current: HRUser = Depends(get_current_staff)):
    """Withdraw access before the candidate has used it — one grant, several,
    or (with no `permission_ids`) everything still open.

    Taking access away is a decision worth explaining, so the reason goes to
    the audit log; the candidate may already have seen the field open, and this
    is what says why it closed again. One call is one audited action, so
    closing five fields at once reads as one entry, not five."""
    scope.get_scoped_candidate(db, candidate_id, current)
    active = edit_access.active_permissions(db, candidate_id)

    if payload.permission_ids:
        wanted = set(payload.permission_ids)
        perms = [p for p in active if p.id in wanted]
        if len(perms) != len(wanted):
            raise HTTPException(
                status_code=400,
                detail="Some of those are already used or revoked. Reload the page.")
    else:
        perms = active
    if not perms:
        raise HTTPException(status_code=400,
                             detail="Nothing is open for this candidate to edit.")

    reason = _clean_reason(payload.reason)
    change_set_id = uuid4().hex
    now = datetime.now(timezone.utc)
    for perm in perms:
        perm.status = EditPermissionStatus.REVOKED.value
        perm.resolved_at = now
        # No value changed — this records the access event itself, so the trail
        # explains a field that was opened and then closed without an edit.
        db.add(FieldEditLog(
            candidate_id=perm.candidate_id, form_type=edit_access.owning_form(perm.form_type),
            field_name=edit_access.audit_field_name(perm), old_value=None, new_value=None,
            action="REVOKE", reason=reason, actor_role="HR", edited_by_hr_id=current.id,
            permission_id=perm.id, change_set_id=change_set_id))
    db.commit()
    return {"detail": f"Edit access revoked for {len(perms)} field(s). "
                       "The candidate can no longer change them.",
            "revoked": len(perms)}


@router.get("/candidates/{candidate_id}/audit", response_model=list[AuditEntryOut])
def candidate_audit_trail(candidate_id: int, db: Session = Depends(get_db),
                           current: HRUser = Depends(get_current_staff)):
    """Every change made to this candidate's submitted data, newest first."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    hr_names = _hr_names(db)
    entries = (db.query(FieldEditLog)
                 .filter(FieldEditLog.candidate_id == candidate_id)
                 .order_by(FieldEditLog.edited_at.desc(), FieldEditLog.id.desc()).all())
    # One lookup for every file either side of every entry references.
    file_ids = {i for e in entries for i in (e.old_file_id, e.new_file_id) if i}
    snapshots = {s.id: s for s in db.query(DocumentSnapshot).filter(
        DocumentSnapshot.id.in_(file_ids)).all()} if file_ids else {}

    def as_file(snapshot_id):
        snap = snapshots.get(snapshot_id)
        if not snap:
            return None
        return AuditFileOut(
            id=snap.id, filename=snap.original_filename, content_type=snap.content_type,
            available=os.path.isfile(upload_path(snap.stored_filename)))

    out = []
    for e in entries:
        # Rows written before the log grew an actor column were all HR edits.
        role = e.actor_role or "HR"
        actor = (candidate.name if role == "CANDIDATE"
                  else hr_names.get(e.edited_by_hr_id))
        out.append(AuditEntryOut(
            id=e.id, form_type=e.form_type, field_name=e.field_name,
            old_value=e.old_value, new_value=e.new_value, action=e.action,
            reason=e.reason, actor_role=role, actor_name=actor, edited_at=e.edited_at,
            change_set_id=e.change_set_id,
            old_file=as_file(e.old_file_id), new_file=as_file(e.new_file_id)))
    return out


@router.get("/document-snapshots/{snapshot_id}/download")
def download_snapshot(snapshot_id: int, db: Session = Depends(get_db),
                       current: HRUser = Depends(get_current_staff)):
    """Open either side of a document change straight from the audit trail —
    the file that was replaced as well as the one that replaced it."""
    snap = db.query(DocumentSnapshot).filter(DocumentSnapshot.id == snapshot_id).first()
    if not snap:
        raise HTTPException(status_code=404, detail="That version is not on record")
    scope.get_scoped_candidate(db, snap.candidate_id, current)
    path = upload_path(snap.stored_filename)
    if not os.path.isfile(path):
        raise HTTPException(
            status_code=404,
            detail=f"'{snap.original_filename}' is recorded but its file is missing from "
                    "the server's uploads folder.")
    return FileResponse(path, filename=snap.original_filename,
                         media_type=snap.content_type or "application/octet-stream")


# ---------------------------------------------------------------------------
# Approve / reject after the (final) interview round
# ---------------------------------------------------------------------------

@router.post("/candidates/{candidate_id}/approve")
def approve_candidate(candidate_id: int, payload: DecisionRequest, db: Session = Depends(get_db),
                       current: HRUser = Depends(get_current_staff)):
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    if candidate.stage != CandidateStage.CIF_SUBMITTED:
        raise HTTPException(status_code=400, detail="Candidate is not awaiting a decision")

    # On-Demand Consultants have no follow-up forms: approving their one form
    # leaves only Mark Onboarding Complete (see mark_onboarding_complete).
    # Full Time Consultants fill the CIF first and are approved like anyone else.
    if not candidate.fills_cif:
        sub = db.query(FormSubmission).filter(FormSubmission.candidate_id == candidate_id,
                                               FormSubmission.form_type == FormType.ONDEMAND).first()
        if sub:
            sub.status = FormStatus.APPROVED
            sub.reviewed_at = datetime.now(timezone.utc)
            sub.reviewed_by_hr_id = current.id
        candidate.stage = CandidateStage.APPROVED_FOR_BGV
        db.commit()
        return {"detail": "Consultant form approved. Mark the onboarding complete when ready."}

    # Mark the CIF submission reviewed + approved.
    cif = db.query(FormSubmission).filter(FormSubmission.candidate_id == candidate_id,
                                           FormSubmission.form_type == FormType.CIF).first()
    if cif:
        cif.status = FormStatus.APPROVED
        cif.reviewed_at = datetime.now(timezone.utc)
        cif.reviewed_by_hr_id = current.id

    # Sequential flow, but nothing is sent automatically: approving the CIF
    # makes Document Collection *sendable*, and it stays withdrawn (LOCKED)
    # until HR presses Send (/candidates/{id}/forms/DOCUMENT_COLLECTION/send).
    # Reference Check waits for the documents to be approved, and BGV for the
    # Reference Check — each then needs its own Send.
    # Reference Check is created for Fresher / Trainee candidates only; the
    # Declaration for everyone (sendable once the CIF is approved).
    # Full Time Consultants: Document Collection, then their Consultant form
    # (already on record, LOCKED since the type was set).
    follow_ups = ((FormType.DOCUMENT_COLLECTION, FormType.ONDEMAND)
                  if candidate.consultant_with_cif
                  else (FormType.DOCUMENT_COLLECTION, FormType.REFERENCE_CHECK,
                        FormType.DECLARATION, FormType.BGV)
                  if candidate.uses_reference_check
                  else (FormType.DOCUMENT_COLLECTION, FormType.DECLARATION, FormType.BGV))
    for form_type in follow_ups:
        existing = db.query(FormSubmission).filter(FormSubmission.candidate_id == candidate_id,
                                                     FormSubmission.form_type == form_type).first()
        if not existing:
            db.add(FormSubmission(candidate_id=candidate_id, form_type=form_type,
                                  status=FormStatus.LOCKED))

    candidate.stage = CandidateStage.APPROVED_FOR_BGV
    db.commit()
    return {"detail": "Candidate approved. Send the Document Collection form when you are ready — "
                       "it is not sent automatically."}


@router.post("/candidates/{candidate_id}/reject")
def reject_candidate(candidate_id: int, payload: DecisionRequest, db: Session = Depends(get_db),
                      current: HRUser = Depends(get_current_staff)):
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    if candidate.stage == CandidateStage.REJECTED:
        raise HTTPException(status_code=400, detail="Candidate is already rejected")

    candidate.stage = CandidateStage.REJECTED
    candidate.rejection_reason = payload.reason

    for submission in db.query(FormSubmission).filter(FormSubmission.candidate_id == candidate_id).all():
        if submission.status in (FormStatus.PENDING, FormStatus.SUBMITTED, FormStatus.UNDER_REVIEW):
            submission.status = FormStatus.REJECTED
            submission.reviewed_at = datetime.now(timezone.utc)
            submission.reviewed_by_hr_id = current.id

    db.commit()
    return {"detail": "Candidate rejected. The application will not proceed further."}


@router.post("/candidates/{candidate_id}/mark-complete")
def mark_onboarding_complete(candidate_id: int, db: Session = Depends(get_db),
                              current: HRUser = Depends(get_current_staff)):
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    if candidate.stage != CandidateStage.APPROVED_FOR_BGV:
        raise HTTPException(status_code=400, detail="Candidate is not in the BGV/Document stage")
    # The documents still have to be approved — that is the review this stage
    # exists for. BGV does not: whether it is needed at all is HR's call, so a
    # BGV that was never sent, or is still with the candidate, does not block.
    approved = {s.form_type for s in db.query(FormSubmission).filter(
        FormSubmission.candidate_id == candidate_id,
        FormSubmission.status == FormStatus.APPROVED).all()}
    # On-Demand Consultants have no documents stage: their one form is the review.
    if candidate.candidate_type == CandidateType.ONDEMAND:
        if FormType.ONDEMAND not in approved:
            raise HTTPException(status_code=400,
                                 detail="Cannot mark complete: the Consultant form has "
                                        "not been approved yet.")
    elif FormType.DOCUMENT_COLLECTION not in approved:
        raise HTTPException(status_code=400,
                             detail="Cannot mark complete: the Document Collection form has "
                                    "not been approved yet.")
    candidate.stage = CandidateStage.ONBOARDING_COMPLETE
    db.commit()
    return {"detail": "Onboarding marked complete"}


# ---------------------------------------------------------------------------
# Zoho People sync — "Publish to Zoho People" button on the candidate page.
# See app/services/zoho_push.py, which wraps integrations/zoho/zoho_client.py.
# ---------------------------------------------------------------------------

# Data is only trustworthy enough to leave the building once BGV has been
# reached — pushing an unreviewed CIF would just mean re-pushing it later.
_ZOHO_PUSH_STAGES = {CandidateStage.APPROVED_FOR_BGV, CandidateStage.ONBOARDING_COMPLETE}


def _pushed_by_note(result: dict) -> str:
    """Appended when the record could not be assigned to the pushing HR, or
    fields their Zoho role cannot see were left out."""
    note = zoho_push._hidden_note(result.get("hidden_fields") or [])
    if result.get("kept_tables"):
        note += (f" The {' / '.join(result['kept_tables'])} table(s) were not re-sent and keep "
                 "their existing rows in Zoho, because your Zoho role cannot delete table rows "
                 "there; a Zoho People admin can grant that, then re-sync.")
    if result.get("pushed_by") == "no_employee_id":
        return note + (" Pushed By is empty because your account has no Employee ID; ask your "
                       "Manager or an Admin to set it, then re-sync.")
    if result.get("pushed_by") == "no_field" and settings.ZOHO_PUSHED_BY_FIELD:
        return note + (f" This Zoho form has no {settings.ZOHO_PUSHED_BY_FIELD} field, so the "
                       "record is not assigned to you there.")
    return note


def _zoho_actor(db: Session, current: HRUser) -> "zoho_oauth.ZohoActor":
    """Whose Zoho token a push runs on. 428 tells the page to offer Connect Zoho."""
    try:
        return zoho_oauth.actor_for(db, current)
    except zoho_oauth.ZohoNotConnected as exc:
        raise HTTPException(status_code=428, detail=str(exc))
    except zoho_oauth.ZohoAuthError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


def _record_zoho_push(db: Session, candidate, target: str, result: dict, current: HRUser,
                      actor: "zoho_oauth.ZohoActor") -> None:
    """Who pushed which Zoho record, as whom (see ZohoPushRecord). Adds
    result["added_by"] when ZOHO_VERIFY_ADDED_BY reads it back."""
    added_by = (zoho_push.read_added_by(actor.token, result["form"], result["record_id"])
                if settings.ZOHO_VERIFY_ADDED_BY else None)
    result["added_by"] = added_by
    db.add(ZohoPushRecord(
        candidate_id=candidate.id, target=target, form=result["form"],
        record_id=str(result["record_id"]), created=bool(result.get("created")),
        pushed_by_hr_id=current.id, auth_mode=actor.mode,
        assigned_employee_record_id=(actor.employee_record_id
                                     if result.get("pushed_by") == "linked" else None),
        pushed_by_status=result.get("pushed_by"), added_by=added_by))


def _run_zoho_push(db: Session, candidate, target: str, current: HRUser) -> dict:
    """Shared body of both Zoho buttons. `target` picks the form and the
    Candidate columns its record is tracked in (zoho_* / zoho_cand_*)."""
    if candidate.stage not in _ZOHO_PUSH_STAGES:
        raise HTTPException(
            status_code=400,
            detail="Only candidates approved for BGV, or fully onboarded, can be "
                    "published to Zoho People.")

    prefix = zoho_push.TARGETS[target]["prefix"]
    actor = _zoho_actor(db, current)
    try:
        was_synced_before = bool(getattr(candidate, prefix + "record_id"))
        result = zoho_push.push_candidate(db, candidate, target=target, actor=actor)
    except zoho_push.ZohoPushError as exc:
        setattr(candidate, prefix + "last_error", str(exc)[:2000])
        db.commit()
        raise HTTPException(status_code=502, detail=str(exc))

    setattr(candidate, prefix + "record_id", result["record_id"])
    setattr(candidate, prefix + "status", result["status"])
    setattr(candidate, prefix + "synced_at", datetime.now(timezone.utc))
    setattr(candidate, prefix + "last_error", None)
    result["created"] = not was_synced_before
    _record_zoho_push(db, candidate, target, result, current, actor)
    db.commit()

    form_label = "the Zoho Candidate form" if target == "candidate" else "Zoho People"
    detail = (f"Draft updated in {form_label} (record {result['record_id']})."
              if was_synced_before else
              f"Draft created in {form_label} (record {result['record_id']}).")
    detail += _pushed_by_note(result)    # tabular_rows still rides in the response for the caller/logs; it is left
    # out of the message because the API reports success for tabular writes it
    # did not actually make, so the count promised more than it could confirm.
    return {"detail": detail, **result}


@router.post("/candidates/{candidate_id}/zoho/push")
def push_candidate_to_zoho(candidate_id: int, db: Session = Depends(get_db),
                            current: HRUser = Depends(get_current_staff)):
    """Publish this candidate into Zoho People's Confirmation_Process_Form.
    The first call inserts a Zoho draft record; every call after that updates
    the same record (never a second insert). Nothing is sent unless
    ZOHO_CANDIDATE_WRITE_FORM is configured in .env — see
    integrations/zoho/README.md."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    return _run_zoho_push(db, candidate, "confirmation", current)


@router.post("/candidates/{candidate_id}/zoho/candidate-form/push")
def push_candidate_to_zoho_candidate_form(candidate_id: int, db: Session = Depends(get_db),
                                           current: HRUser = Depends(get_current_staff)):
    """Same as /zoho/push, but into Zoho's "Candidate" form using
    integrations/zoho/field_map_candidate.json. Tracked in its own zoho_cand_*
    columns, so it never touches the Confirmation_Process_Form record.
    Nothing is sent unless ZOHO_CANDIDATE_PROFILE_WRITE_FORM is set in .env."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    return _run_zoho_push(db, candidate, "candidate", current)


@router.post("/candidates/{candidate_id}/zoho/reference-check/push")
def push_reference_check_to_zoho(candidate_id: int, db: Session = Depends(get_db),
                                 current: HRUser = Depends(get_current_staff)):
    """Upload the generated Reference Check PDF (same file as
    /reference-check/pdf) into the Reference_check field of Zoho's
    "Documents Collection - Trainee" form. Tracked in zoho_ref_* columns."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    if candidate.stage not in _ZOHO_PUSH_STAGES:
        raise HTTPException(
            status_code=400,
            detail="Only candidates approved for BGV, or fully onboarded, can be "
                    "published to Zoho People.")
    actor = _zoho_actor(db, current)
    try:
        result = zoho_push.push_reference_check(candidate, actor=actor)
    except zoho_push.ZohoPushError as exc:
        candidate.zoho_ref_last_error = str(exc)[:2000]
        db.commit()
        raise HTTPException(status_code=502, detail=str(exc))

    candidate.zoho_ref_record_id = result["record_id"]
    candidate.zoho_ref_status = result["status"]
    candidate.zoho_ref_synced_at = datetime.now(timezone.utc)
    candidate.zoho_ref_last_error = None
    _record_zoho_push(db, candidate, "reference", result, current, actor)
    db.commit()
    verb = "Created" if result["created"] else "Updated"
    return {"detail": f"{verb} Zoho Documents Collection record {result['record_id']} "
                      f"with the Referee Check PDF.{_pushed_by_note(result)}", **result}


@router.post("/candidates/{candidate_id}/zoho/declaration/push")
def push_declaration_to_zoho(candidate_id: int, db: Session = Depends(get_db),
                             current: HRUser = Depends(get_current_staff)):
    """Write the Declaration form's pending documents (status, expected date,
    Declaration PDF) into Zoho's "New Joiner Documents Track" form. Tracked in
    zoho_decl_* columns."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    if candidate.stage not in _ZOHO_PUSH_STAGES:
        raise HTTPException(
            status_code=400,
            detail="Only candidates approved for BGV, or fully onboarded, can be "
                    "published to Zoho People.")
    actor = _zoho_actor(db, current)
    try:
        result = zoho_push.push_declaration(candidate, actor=actor)
    except zoho_push.ZohoPushError as exc:
        candidate.zoho_decl_last_error = str(exc)[:2000]
        db.commit()
        raise HTTPException(status_code=502, detail=str(exc))

    candidate.zoho_decl_record_id = result["record_id"]
    candidate.zoho_decl_status = result["status"]
    candidate.zoho_decl_synced_at = datetime.now(timezone.utc)
    candidate.zoho_decl_last_error = None
    _record_zoho_push(db, candidate, "declaration", result, current, actor)
    db.commit()
    verb = "Created" if result["created"] else "Updated"
    note = ("" if result["employee_linked"] else
            " Employee Name is left empty because the candidate is not a Zoho employee yet "
            "(they are named in Comments); re-sync once they are to fill it in.")
    return {"detail": f"{verb} Zoho New Joiner Documents Track record {result['record_id']} "
                      f"from the Declaration form.{note}{_pushed_by_note(result)}", **result}


@router.get("/candidates/{candidate_id}/zoho/documents/lookup")
def lookup_documents_record(candidate_id: int, email: str,
                            db: Session = Depends(get_db),
                            current: HRUser = Depends(get_current_staff)):
    """Which Zoho Documents Collection record an email points at (name,
    Pre-Induction ID), so HR confirms it before the push writes to it."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    actor = _zoho_actor(db, current)
    try:
        return zoho_push.find_documents_record(actor.token, candidate, email)
    except zoho_push.ZohoPushError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.get("/candidates/{candidate_id}/zoho/pre-induction/form")
def pre_induction_form(candidate_id: int, db: Session = Depends(get_db),
                       current: HRUser = Depends(get_current_staff)):
    """Fields, live Zoho options and pre-filled values for the Pre-Induction
    popup HR fills when Zoho has no Pre-Induction record for the candidate."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    actor = _zoho_actor(db, current)
    try:
        return zoho_push.pre_induction_form(actor.token, candidate)
    except zoho_push.ZohoPushError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.post("/candidates/{candidate_id}/zoho/documents/push")
def push_documents_to_zoho(candidate_id: int, body: DocumentsPushRequest | None = None,
                           db: Session = Depends(get_db),
                           current: HRUser = Depends(get_current_staff)):
    """Upload the Document Collection files plus the CIF / Declaration (and,
    for trainees, Reference Check) PDFs into Zoho's Documents Collection form
    for the candidate's type. With zoho_email, into exactly the record with
    that email. Tracked in zoho_doc_* columns."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    if candidate.stage not in _ZOHO_PUSH_STAGES:
        raise HTTPException(status_code=400,
                            detail="Only candidates approved for BGV / Document Collection can be "
                                   "published to Zoho People.")
    actor = _zoho_actor(db, current)
    zoho_email = (body.zoho_email or "").strip() if body else ""
    try:
        form, _entry = zoho_push.documents_target(candidate)
        result = zoho_push.push_documents(candidate, actor=actor, zoho_email=zoho_email or None,
                                          pre_induction=body.pre_induction if body else None)
    except zoho_push.ZohoPushError as exc:
        candidate.zoho_doc_last_error = str(exc)[:2000]
        db.commit()
        raise HTTPException(status_code=502, detail=str(exc))

    import json
    same_record = (candidate.zoho_doc_record_id == result["record_id"]
                   and candidate.zoho_doc_form == form)
    try:
        sent = json.loads(candidate.zoho_doc_sent or "{}") if same_record else {}
    except ValueError:
        sent = {}
    sent.update(result.get("sent") or {})
    candidate.zoho_doc_sent = json.dumps(sent)
    candidate.zoho_doc_record_id = result["record_id"]
    candidate.zoho_doc_form = form
    candidate.zoho_doc_status = result["status"]
    candidate.zoho_doc_synced_at = datetime.now(timezone.utc)
    candidate.zoho_doc_last_error = None
    _record_zoho_push(db, candidate, "documents", result, current, actor)
    db.commit()
    verb = "Created" if result["created"] else "Updated"
    skipped = (" Not sent yet: " + "; ".join(result["skipped"]) + "."
               if result["skipped"] else "")
    which = f" ({zoho_email})" if zoho_email else ""
    unchanged = (f" {result['unchanged']} unchanged document(s) were already in Zoho and "
                 "not re-uploaded." if result.get("unchanged") else "")
    pre = ("" if not result.get("pre_created") else
           f"Saved a Zoho Pre-Induction draft ({result['pre_created']}) because some mandatory "
           "fields were blank; Zoho cannot link a draft, so complete it in Zoho and set the "
           "Pre-Induction ID on the Documents record. Then "
           if result.get("pre_draft") else
           f"Created Zoho Pre-Induction record {result['pre_created']}, then ")
    if pre:
        verb = verb.lower()
    refused = (f" Zoho would not link it to Pre-Induction record {result['link_refused']} "
               "(probably still a draft), so the Pre-Induction ID is empty: complete that "
               "record in Zoho, then set the Pre-Induction ID on this one."
               if result.get("link_refused") else "")
    if result.get("pre_linked") and not result.get("pre_created"):
        refused = f" Linked to Pre-Induction record {result['pre_record_id']}." + refused
    if result.get("old_unlinked"):
        refused += (f" Zoho created this linked record itself, so the documents went there; "
                    f"delete the older unlinked record {result['old_unlinked']} in Zoho.")
    filled = (f" Filled on the Pre-Induction record: {', '.join(result['pre_filled'])}."
              if result.get("pre_filled") else "")
    if result.get("pre_fill_error"):
        filled = (" Could not fill the Pre-Induction record's photo / contact / blood group: "
                  f"{result['pre_fill_error']}")
    return {"detail": f"{pre}{verb} Zoho {form} record {result['record_id']}{which} with "
                      f"{result['files']} document(s).{refused}{filled}{unchanged}{skipped}"
                      f"{_pushed_by_note(result)}", **result}


@router.post("/candidates/{candidate_id}/zoho/ondemand/push")
def push_ondemand_to_zoho(candidate_id: int, db: Session = Depends(get_db),
                          current: HRUser = Depends(get_current_staff)):
    """Write the Consultant form (details plus uploads) into Zoho's Consultant
    Tracker as a normal record (skip mandatory, not a draft). Full Time types
    need their Pre-Induction record first. Tracked in zoho_od_* columns."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    if candidate.candidate_type.value != "ONDEMAND":
        raise HTTPException(status_code=400,
                            detail="Only Consultants go to the Zoho Consultant Tracker.")
    actor = _zoho_actor(db, current)
    try:
        result = zoho_push.push_ondemand(candidate, actor=actor)
    except zoho_push.ZohoPushError as exc:
        candidate.zoho_od_last_error = str(exc)[:2000]
        db.commit()
        raise HTTPException(status_code=502, detail=str(exc))

    candidate.zoho_od_record_id = result["record_id"]
    if result.get("pre_induction_id"):
        candidate.zoho_od_pre_induction_id = result["pre_induction_id"]
    candidate.zoho_od_status = result["status"]
    candidate.zoho_od_synced_at = datetime.now(timezone.utc)
    candidate.zoho_od_last_error = None
    _record_zoho_push(db, candidate, "ondemand", result, current, actor)
    db.commit()
    verb = "Created" if result["created"] else "Updated"
    linked = ("" if not result.get("pre_induction_id") else
              f" This is the record Zoho made for Pre-Induction {result['pre_induction_id']}."
              if not result["created"] else
              f" Zoho had not made a record for Pre-Induction {result['pre_induction_id']}, so "
              "one was created and linked to it.")
    draft = (f" The earlier draft {result['old_draft']} is still in Zoho; delete it there."
             if result.get("old_draft") else "")
    return {"detail": f"{verb} Zoho Consultant Tracker record {result['record_id']} from the "
                      f"Consultant form.{linked} Fill the remaining fields in Zoho."
                      f"{draft}{_pushed_by_note(result)}", **result}


@router.post("/candidates/{candidate_id}/zoho/ondemand/pre-induction")
def create_consultant_pre_induction(candidate_id: int, db: Session = Depends(get_db),
                                    current: HRUser = Depends(get_current_staff)):
    """Full Time / Corp to Corp (Full Time) consultants: create their Zoho
    Pre-Induction record (skip mandatory, not a draft), or adopt the one
    Zoho already has for their email. The Consultant Tracker push links to it."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    if candidate.candidate_type.value != "ONDEMAND":
        raise HTTPException(status_code=400, detail="Only Consultants use this button.")
    if candidate.zoho_od_pre_record_id:
        raise HTTPException(status_code=400,
                            detail="The Pre-Induction record already exists "
                                   f"({candidate.zoho_od_pre_induction_id or candidate.zoho_od_pre_record_id}).")
    actor = _zoho_actor(db, current)
    try:
        result = zoho_push.create_consultant_pre_induction(candidate, actor=actor)
    except zoho_push.ZohoPushError as exc:
        candidate.zoho_od_last_error = str(exc)[:2000]
        db.commit()
        raise HTTPException(status_code=502, detail=str(exc))

    candidate.zoho_od_pre_record_id = result["record_id"]
    candidate.zoho_od_pre_induction_id = result["pre_induction_id"] or None
    candidate.zoho_od_last_error = None
    _record_zoho_push(db, candidate, "od_pre_induction", result, current, actor)
    db.commit()
    which = result["pre_induction_id"] or result["record_id"]
    return {"detail": (f"Created Zoho Pre-Induction record {which}." if result["created"] else
                       f"Zoho already had Pre-Induction record {which} for this email; "
                       "it will be used.")
                      + " Now upload the documents to the Consultant Tracker."
                      + _pushed_by_note(result), **result}


# ---------------------------------------------------------------------------
# Review BGV / Document Collection submissions individually
# ---------------------------------------------------------------------------

@router.post("/submissions/{submission_id}/review")
def review_submission(submission_id: int, payload: ReviewSubmissionRequest, db: Session = Depends(get_db),
                       current: HRUser = Depends(get_current_staff)):
    submission = db.query(FormSubmission).filter(FormSubmission.id == submission_id).first()
    if not submission:
        raise HTTPException(status_code=404, detail="Submission not found")
    candidate = scope.get_scoped_candidate(db, submission.candidate_id, current)

    # A review is a decision, not an arbitrary status write: LOCKED/PENDING/
    # SUBMITTED must never be reachable through this endpoint.
    _ALLOWED_DECISIONS = (FormStatus.APPROVED, FormStatus.REJECTED, FormStatus.UNDER_REVIEW)
    try:
        decision = FormStatus(payload.decision)
    except ValueError:
        decision = None
    if decision not in _ALLOWED_DECISIONS:
        raise HTTPException(status_code=400,
                             detail="Decision must be APPROVED, REJECTED, or UNDER_REVIEW")

    # The CIF gate lives at /candidates/{id}/approve|reject, which also moves
    # the candidate's stage; approving a CIF here would leave the stage behind
    # and let the candidate overwrite an approved form.
    # A Full Time Consultant's Consultant form comes after the CIF decision,
    # so it is reviewed here like any other follow-up form.
    if (submission.form_type == FormType.CIF
            or (submission.form_type == FormType.ONDEMAND and not candidate.consultant_with_cif)):
        name = "CIF" if submission.form_type == FormType.CIF else "The Consultant form"
        raise HTTPException(status_code=400,
                             detail=f"{name} is reviewed via the candidate Approve/Reject decision, "
                                    "not per-submission review")

    # Nothing to review until the candidate has actually submitted.
    if submission.status in (FormStatus.LOCKED, FormStatus.PENDING):
        raise HTTPException(status_code=400,
                             detail="The candidate has not submitted this form yet")

    submission.status = decision
    submission.review_notes = payload.notes
    submission.reviewed_at = datetime.now(timezone.utc)
    submission.reviewed_by_hr_id = current.id

    # Approving a form never opens the next one automatically: once the
    # documents are approved HR sends the Reference Check, and once that is
    # approved, BGV — or finishes the onboarding there and then.
    db.commit()
    if submission.status == FormStatus.APPROVED:
        if submission.form_type == FormType.DOCUMENT_COLLECTION and candidate.consultant_with_cif:
            return {"detail": "Documents approved. Send the Consultant form when you are ready."}
        if submission.form_type == FormType.ONDEMAND:
            return {"detail": "Consultant form approved. Mark the onboarding complete when ready."}
        if submission.form_type == FormType.DOCUMENT_COLLECTION:
            next_form = "Reference Check" if candidate.uses_reference_check else "BGV"
            return {"detail": f"Documents approved. Send the {next_form} form if you need it, "
                               "or mark the onboarding complete."}
        if submission.form_type == FormType.REFERENCE_CHECK:
            return {"detail": "Reference Check approved. Send the BGV form if you need it, "
                               "or mark the onboarding complete."}
        if submission.form_type == FormType.DECLARATION:
            return {"detail": "Declaration approved."}
    return {"detail": "Submission reviewed"}


# ---------------------------------------------------------------------------
# Opening a form for the candidate
#
# A form is open when its FormSubmission row is PENDING and withheld when it
# is LOCKED, which is what FormStatus.LOCKED has always meant. Every form can
# be sent and taken back by hand. Only the CIF opens by itself (at invite);
# Document Collection and BGV stay LOCKED until HR presses Send.
# ---------------------------------------------------------------------------


def _send_blocker(form: FormType, candidate: Candidate, db: Session) -> str | None:
    """Why this form cannot be opened yet, or None when it can.

    The onboarding runs CIF -> Document Collection -> Reference Check -> BGV,
    and a form sent out of turn would ask the candidate for details the step
    before it decides.
    """
    def approved(prev: FormType) -> bool:
        row = db.query(FormSubmission).filter(
            FormSubmission.candidate_id == candidate.id,
            FormSubmission.form_type == prev).first()
        return row is not None and row.status == FormStatus.APPROVED

    # A Full Time Consultant runs CIF -> Document Collection -> Consultant
    # form; nothing else (no Declaration, Reference Check or BGV).
    if candidate.consultant_with_cif:
        if form is FormType.ONDEMAND:
            if not approved(FormType.DOCUMENT_COLLECTION):
                return ("Approve this consultant's Document Collection form before "
                        "sending the Consultant form.")
            return None
        if form not in (FormType.CIF, FormType.DOCUMENT_COLLECTION):
            return "Full Time Consultants fill only the CIF, Document Collection and Consultant form."
    # An On-Demand Consultant fills only the Consultant form, which
    # is open from the invite; nobody else ever gets it.
    elif (form is FormType.ONDEMAND) != (candidate.candidate_type == CandidateType.ONDEMAND):
        return ("Consultants fill only the Consultant form."
                if candidate.candidate_type == CandidateType.ONDEMAND
                else "The Consultant form is only for Consultants.")

    if form is FormType.DOCUMENT_COLLECTION:
        if candidate.stage in (CandidateStage.INVITED, CandidateStage.CIF_SUBMITTED):
            return ("Approve this candidate's CIF before opening the "
                    "Document Collection form.")
    elif form is FormType.DECLARATION:
        if candidate.stage in (CandidateStage.INVITED, CandidateStage.CIF_SUBMITTED):
            return "Approve this candidate's CIF before sending the Declaration form."
    elif form is FormType.EXPERIENCE_DECLARATION:
        return "The Relieving / Experience Letter Declaration is no longer used."
    elif form is FormType.REFERENCE_CHECK:
        if not candidate.uses_reference_check:
            return "The Reference Check is only for Fresher / Trainee candidates."
        if not approved(FormType.DOCUMENT_COLLECTION):
            return ("Approve this candidate's Document Collection form before "
                    "sending the Reference Check.")
    elif form is FormType.BGV:
        if not candidate.uses_reference_check:
            if not approved(FormType.DOCUMENT_COLLECTION):
                return ("Approve this candidate's Document Collection form before "
                        "sending Background Verification.")
        elif not approved(FormType.REFERENCE_CHECK):
            return ("Approve this candidate's Reference Check form before "
                    "sending Background Verification.")
    return None


@router.post("/candidates/{candidate_id}/forms/{form_type}/send")
def send_form(candidate_id: int, form_type: str, db: Session = Depends(get_db),
               current: HRUser = Depends(get_current_staff)):
    """Open one form for the candidate to fill in."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    try:
        form = FormType(form_type)
    except ValueError:
        raise HTTPException(status_code=404, detail="Unknown form")
    if candidate.stage == CandidateStage.REJECTED:
        raise HTTPException(status_code=400,
                             detail="This candidate is rejected — no form can be sent.")
    blocker = _send_blocker(form, candidate, db)
    if blocker:
        raise HTTPException(status_code=400, detail=blocker)

    submission = db.query(FormSubmission).filter(
        FormSubmission.candidate_id == candidate_id,
        FormSubmission.form_type == form).first()
    title = edit_access.form_title(form_type)
    if submission is None:
        db.add(FormSubmission(candidate_id=candidate_id, form_type=form,
                              status=FormStatus.PENDING))
    elif submission.status == FormStatus.LOCKED:
        submission.status = FormStatus.PENDING
    elif submission.status == FormStatus.PENDING:
        return {"detail": f"{title} is already open for this candidate."}
    else:
        # Submitted, approved or rejected: re-opening would put the record HR
        # reviewed back in the candidate's hands. Field-level edit access is
        # the supported way to change something at that point.
        raise HTTPException(
            status_code=400,
            detail=f"The candidate has already submitted their {title} form. "
                    "Open individual fields instead if something needs correcting.")
    db.commit()
    return {"detail": f"{title} sent to the candidate."}


@router.post("/candidates/{candidate_id}/forms/{form_type}/unsend")
def unsend_form(candidate_id: int, form_type: str, db: Session = Depends(get_db),
                 current: HRUser = Depends(get_current_staff)):
    """Take back a form the candidate has not filled in yet."""
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    try:
        form = FormType(form_type)
    except ValueError:
        raise HTTPException(status_code=404, detail="Unknown form")

    submission = db.query(FormSubmission).filter(
        FormSubmission.candidate_id == candidate_id,
        FormSubmission.form_type == form).first()
    title = edit_access.form_title(form_type)
    if submission is None or submission.status == FormStatus.LOCKED:
        return {"detail": f"{title} is not open for this candidate."}
    if submission.status != FormStatus.PENDING:
        # Only an untouched form can be taken back. Past that it holds the
        # candidate's work, and HR may still need to review it.
        raise HTTPException(
            status_code=400,
            detail=f"The candidate has already submitted their {title} form, "
                    "so access can no longer be withdrawn.")
    submission.status = FormStatus.LOCKED
    db.commit()
    return {"detail": f"{title} withdrawn — the candidate can no longer see it."}


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------

@router.get("/documents/{document_id}/download")
def download_document(document_id: int, db: Session = Depends(get_db), current: HRUser = Depends(get_current_staff)):
    doc = db.query(Document).filter(Document.id == document_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    scope.get_scoped_candidate(db, doc.candidate_id, current)
    path = upload_path(doc.stored_filename)
    # A DB row whose file is gone from disk must not become a 500: an
    # unhandled error is returned without CORS headers, so the browser
    # reports only "Failed to fetch" and hides the real cause.
    if not os.path.isfile(path):
        raise HTTPException(
            status_code=404,
            detail=(f"'{doc.original_filename}' is recorded but its file is missing from "
                     "the server's uploads folder. Ask the candidate to upload it again."),
        )
    return FileResponse(path, filename=doc.original_filename,
                         media_type=doc.content_type or "application/octet-stream")


# Which uploads each form expects — HR may only replace a file the form
# actually asks for, so an arbitrary field_key can't be injected.
_FORM_FILE_FIELDS = {
    FormType.CIF: set(CIF_FILE_FIELDS),
    FormType.BGV: set(BGV_FILE_FIELDS),
    FormType.DOCUMENT_COLLECTION: set(DOC_FILE_FIELDS),
    FormType.REFERENCE_CHECK: set(REF_CHECK_FILE_FIELDS),
    FormType.DECLARATION: set(DECLARATION_FILE_FIELDS),
    FormType.ONDEMAND: set(ONDEMAND_FILE_FIELDS),
}


@router.post("/candidates/{candidate_id}/documents/{form}/{field_key}")
def upload_document(candidate_id: int, form: str, field_key: str,
                     file: UploadFile = File(...), reason: str | None = Form(None),
                     db: Session = Depends(get_db),
                     current: HRUser = Depends(get_current_staff)):
    """Attach (or replace) one uploaded file on a candidate's form.

    Mirrors the candidate-side upload path: the new file is written and
    validated first, the old row is dropped, and the old file is removed from
    disk only after the transaction commits — a mid-request failure must not
    destroy the document already on record.
    """
    candidate = scope.get_scoped_candidate(db, candidate_id, current)
    try:
        form_type = FormType(form)
    except ValueError:
        raise HTTPException(status_code=400, detail="Unknown form")
    if field_key not in _FORM_FILE_FIELDS.get(form_type, set()):
        raise HTTPException(status_code=400, detail="This form does not collect that document")

    original, stored = save_upload(file, candidate_id, form, field_key)
    try:
        replaced = db.query(Document).filter(Document.candidate_id == candidate_id,
                                              Document.form_type == form_type,
                                              Document.field_key == field_key).all()
        # The file being replaced is kept on disk and pinned by a snapshot, so
        # the audit trail can still open what the document used to contain.
        old_snapshot = snapshot_document(db, replaced[0]) if replaced else None
        old_name = replaced[0].original_filename if replaced else None
        for doc in replaced:
            db.delete(doc)
        db.flush()

        new_doc = Document(candidate_id=candidate_id, form_type=form_type, field_key=field_key,
                            original_filename=original, stored_filename=stored,
                            content_type=file.content_type)
        # HR is deliberately replacing this file, so the verdict is recorded
        # for the checklist but never refuses the upload.
        verdict = doc_validator.validate_path(
            upload_path(stored), file.content_type, file.filename or "", field_key,
            doc_validator.profile_dict(candidate.profile))
        doc_validator.apply_to(new_doc, verdict)
        db.add(new_doc)
        db.flush()
        new_snapshot = snapshot_document(db, new_doc)

        db.add(FieldEditLog(candidate_id=candidate_id, form_type=form, field_name=field_key,
                             old_value=old_name, new_value=original, action="EDIT",
                             reason=_clean_reason(reason), actor_role="HR",
                             edited_by_hr_id=current.id,
                             old_file_id=old_snapshot.id if old_snapshot else None,
                             new_file_id=new_snapshot.id))
        db.commit()
    except Exception:
        try:
            os.remove(upload_path(stored))
        except OSError:
            pass
        raise
    return {"detail": "Document uploaded", "check": verdict.as_dict()}


@router.delete("/documents/{document_id}")
def delete_document(document_id: int, reason: str | None = None,
                     db: Session = Depends(get_db),
                     current: HRUser = Depends(get_current_staff)):
    """Remove one uploaded file. The form then shows it as not submitted."""
    doc = db.query(Document).filter(Document.id == document_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    scope.get_scoped_candidate(db, doc.candidate_id, current)
    # Pinned before deleting the row: the file stays on disk so the trail can
    # still show what was removed.
    snapshot = snapshot_document(db, doc)
    db.add(FieldEditLog(candidate_id=doc.candidate_id, form_type=doc.form_type.value,
                         field_name=doc.field_key, old_value=doc.original_filename,
                         new_value=None, action="DELETE", reason=_clean_reason(reason),
                         actor_role="HR", edited_by_hr_id=current.id,
                         old_file_id=snapshot.id))
    db.delete(doc)
    db.commit()
    return {"detail": "Document deleted"}
