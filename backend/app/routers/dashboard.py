"""Master Admin dashboard: onboarding KPIs, read-only.

    GET /admin/dashboard?days=90                      every figure on the page
    GET /admin/dashboard/candidates/{id}/journey      one candidate's history
    POST /admin/dashboard/ai-report?days=90           write + save an AI hiring report (AG-05)
    GET  /admin/dashboard/ai-reports                  saved reports, newest first
    GET  /admin/dashboard/ai-reports/{id}             one saved report
    GET  /admin/dashboard/ai-reports/{id}/pdf         one saved report as a LevelShift PDF
    DELETE /admin/dashboard/ai-reports/{id}           delete one saved report
    DELETE /admin/dashboard/ai-reports                delete every saved report

`days` picks the period (30, 90, 180, 365; 0 = all time). Figures that
describe the pipeline *now* (in progress, awaiting review, needs attention)
ignore it. Cohort figures (funnel, location, source, type) use the
candidates invited in the period; event figures (trend, turnaround,
activity) use events that happened in it.

Aggregation is done in Python over one eager-loaded query: the candidate
table is small, and the same code then runs on Postgres and the SQLite tests.
"""
import json
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session, selectinload

from app import dashboard_geo
from app.agents import hiring_report
from app.database import get_db
from app.deps import get_current_master_admin
from app.edit_access import form_title
from app.form_definitions import CONSULTANT_TYPES
from app.models import (AIHiringReport, Candidate, CandidateStage, CandidateType, Document, FormStatus,
                        FormSubmission, FormType, HRUser, StaffAuditLog, StaffRole)

router = APIRouter(prefix="/admin/dashboard", tags=["dashboard"])

PERIODS = (0, 30, 90, 180, 365)
REPORT_PERIODS = (0, 30, 60, 90)     # AI hiring report: 30 / 60 / 90 days, all time
REVIEW_SLA_DAYS = 2        # a submitted form waiting longer than this is overdue for HR
CANDIDATE_NUDGE_DAYS = 5   # an open form untouched this long needs a reminder
NEXT_STEP_DAYS = 3         # approved, nothing open or waiting: HR owes the next send
STUCK_DAYS = 7

PIPELINE = (CandidateStage.INVITED, CandidateStage.CIF_SUBMITTED, CandidateStage.APPROVED_FOR_BGV)
STAGE_LABELS = {
    CandidateStage.INVITED: "Invited, form not filled",
    CandidateStage.CIF_SUBMITTED: "Filled, awaiting HR decision",
    CandidateStage.APPROVED_FOR_BGV: "Approved, documents & BGV",
    CandidateStage.ONBOARDING_COMPLETE: "All forms filled",
    CandidateStage.REJECTED: "Rejected",
}
# Order the forms appear in, in the candidate's journey.
FORM_ORDER = [FormType.CIF, FormType.ONDEMAND, FormType.DOCUMENT_COLLECTION,
              FormType.REFERENCE_CHECK, FormType.DECLARATION, FormType.BGV]
WAITING_REVIEW = (FormStatus.SUBMITTED, FormStatus.UNDER_REVIEW)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    """SQLite hands back naive datetimes; everything here is UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _days(a: Optional[datetime], b: Optional[datetime]) -> Optional[float]:
    a, b = _aware(a), _aware(b)
    if not a or not b or b < a:
        return None
    return (b - a).total_seconds() / 86400


def _med(values) -> Optional[float]:
    values = [v for v in values if v is not None]
    return round(median(values), 2) if values else None


def _in(dt, start, end) -> bool:
    dt = _aware(dt)
    return dt is not None and (start is None or dt >= start) and dt < end


def _pct(part, whole) -> Optional[float]:
    return round(100 * part / whole, 1) if whole else None


def _form_name(form: FormType) -> str:
    return "Consultant form" if form == FormType.ONDEMAND else form_title(form.value)


def _type_label(c: Candidate) -> str:
    if c.candidate_type == CandidateType.ONDEMAND:
        return CONSULTANT_TYPES.get(c.consultant_type or "ONDEMAND", "Consultant")
    return c.candidate_type.value.title()


def _completed_at(c: Candidate):
    if c.stage != CandidateStage.ONBOARDING_COMPLETE:
        return None
    return _aware(c.completed_at or c.updated_at)


def _rejected_at(c: Candidate):
    if c.stage != CandidateStage.REJECTED:
        return None
    return _aware(c.rejected_at or c.updated_at)


def _first_form(c: Candidate) -> FormType:
    return FormType.CIF if c.fills_cif else FormType.ONDEMAND


def _sent_at(c: Candidate, s: FormSubmission):
    """When the form opened for the candidate. Rows from before sent_at
    existed: the first form opened at the invite; later ones are unknown."""
    if s.sent_at:
        return _aware(s.sent_at)
    if s.form_type == _first_form(c) and s.status != FormStatus.LOCKED:
        return _aware(c.created_at)
    return None


def _subs(c: Candidate) -> list[FormSubmission]:
    order = {f: i for i, f in enumerate(FORM_ORDER)}
    return sorted(c.visible_submissions, key=lambda s: order.get(s.form_type, 99))


def _last_activity(c: Candidate):
    times = [c.created_at, c.updated_at]
    for s in c.submissions:
        times += [s.sent_at, s.submitted_at, s.reviewed_at]
    return max((_aware(t) for t in times if t), default=None)


def _load(db: Session) -> list[Candidate]:
    return (db.query(Candidate)
              .options(selectinload(Candidate.submissions), selectinload(Candidate.profile),
                       selectinload(Candidate.cif_details), selectinload(Candidate.bgv_addresses))
              .all())


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------

def _buckets(start: Optional[datetime], now: datetime, candidates):
    """Bucket edges for the trend chart: weekly up to 90 days, monthly beyond."""
    if start is None:
        first = min((_aware(c.created_at) for c in candidates if c.created_at), default=now)
        start = first
        weekly = (now - first).days <= 90
    else:
        weekly = (now - start).days <= 90
    edges = []
    if weekly:
        d = (start - timedelta(days=start.weekday())).replace(hour=0, minute=0, second=0,
                                                               microsecond=0)
        while d < now:
            edges.append(d)
            d += timedelta(days=7)
    else:
        d = start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        while d < now:
            edges.append(d)
            d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
        edges = edges[-24:]
    return edges or [now], ("week" if weekly else "month")


def _trend(candidates, start, now):
    edges, unit = _buckets(start, now, candidates)
    rows = [{"start": e, "invited": 0, "onboarded": 0, "rejected": 0} for e in edges]

    # The first week/month edge can fall before the period start: count only
    # events inside the period, so bar totals match the KPI tiles.
    lo = max(edges[0], start) if start else edges[0]

    def put(dt, key):
        dt = _aware(dt)
        if dt is None or dt < lo or dt >= now:
            return
        rows[bisect_right(edges, dt) - 1][key] += 1

    for c in candidates:
        put(c.created_at, "invited")
        put(_completed_at(c), "onboarded")
        put(_rejected_at(c), "rejected")
    return {"unit": unit, "points": rows}


def _funnel(cohort):
    approved_stages = (CandidateStage.APPROVED_FOR_BGV, CandidateStage.ONBOARDING_COMPLETE)
    steps = [0, 0, 0, 0, 0]
    for c in cohort:
        subs = {s.form_type: s for s in c.submissions}
        first = subs.get(_first_form(c))
        filled = bool(first and first.submitted_at) or c.stage in (
            CandidateStage.CIF_SUBMITTED, *approved_stages)
        approved = c.stage in approved_stages or bool(first and first.status == FormStatus.APPROVED)
        docs = subs.get(FormType.DOCUMENT_COLLECTION)
        # Consultants who fill only their one form have no documents step.
        docs_in = approved and (not c.fills_cif or bool(docs and docs.submitted_at))
        steps[0] += 1
        steps[1] += filled
        steps[2] += filled and approved
        steps[3] += filled and approved and docs_in
        steps[4] += c.stage == CandidateStage.ONBOARDING_COMPLETE
    labels = ["Invited", "Filled first form", "Approved by HR", "Documents in", "All forms filled"]
    return [{"label": l, "count": n, "pct_of_invited": _pct(n, steps[0]),
             "pct_of_previous": _pct(n, steps[i - 1]) if i else None}
            for i, (l, n) in enumerate(zip(labels, steps))]


def _turnaround(candidates, start, now):
    out = []
    for form in FORM_ORDER:
        sent = submitted = approved = rejected = open_now = review_now = 0
        fill, review = [], []
        for c in candidates:
            for s in c.visible_submissions:
                if s.form_type != form:
                    continue
                sent_at = _sent_at(c, s)
                sent += _in(sent_at, start, now)
                if _in(s.submitted_at, start, now):
                    submitted += 1
                    fill.append(_days(sent_at, s.submitted_at))
                if _in(s.reviewed_at, start, now) and s.submitted_at:
                    approved += s.status == FormStatus.APPROVED
                    rejected += s.status == FormStatus.REJECTED
                    review.append(_days(s.submitted_at, s.reviewed_at))
                if c.stage in PIPELINE:
                    open_now += s.status == FormStatus.PENDING
                    review_now += s.status in WAITING_REVIEW
        if sent or submitted or open_now or review_now:
            out.append({"form": form.value, "label": _form_name(form), "sent": sent,
                        "submitted": submitted, "approved": approved, "rejected": rejected,
                        "open_now": open_now, "awaiting_review_now": review_now,
                        "median_fill_days": _med(fill), "median_review_days": _med(review),
                        "fill_samples": len([f for f in fill if f is not None]),
                        "review_samples": len([r for r in review if r is not None])})
    return out


def _attention(candidates, staff, now):
    """One row per in-progress candidate who is waiting on someone too long:
    the longest wait wins."""
    rows = []
    for c in candidates:
        if c.stage not in PIPELINE:
            continue
        waits = []
        for s in c.visible_submissions:
            if s.status in WAITING_REVIEW and s.submitted_at:
                d = _days(s.submitted_at, now)
                if d is not None and d > REVIEW_SLA_DAYS:
                    waits.append((d, "HR", f"Review {_form_name(s.form_type)}"))
            elif s.status == FormStatus.PENDING:
                d = _days(_sent_at(c, s) or _aware(s.created_at), now)
                if d is not None and d > CANDIDATE_NUDGE_DAYS:
                    waits.append((d, "Candidate", f"Fill {_form_name(s.form_type)}"))
        if not waits and c.stage == CandidateStage.APPROVED_FOR_BGV and not any(
                s.status in (FormStatus.PENDING, *WAITING_REVIEW) for s in c.visible_submissions):
            d = _days(_last_activity(c), now)
            if d is not None and d > NEXT_STEP_DAYS:
                waits.append((d, "HR", "Send next form or mark all forms filled"))
        if waits:
            d, who, what = max(waits)
            owner = staff.get(c.assigned_hr_id)
            rows.append({"candidate_id": c.id, "candidate": c.name, "type": _type_label(c),
                         "stage": STAGE_LABELS[c.stage], "waiting_on": who, "action": what,
                         "days": round(d, 1), "owner": owner.name if owner else "Unassigned"})
    rows.sort(key=lambda r: -r["days"])
    return rows


def _workload(candidates, staff, start, now):
    by_owner = defaultdict(lambda: {"active": 0, "awaiting_review": 0, "oldest_wait_days": None,
                                    "onboarded": 0, "invited": 0})
    for c in candidates:
        row = by_owner[c.assigned_hr_id]
        row["active"] += c.stage in PIPELINE
        row["onboarded"] += _in(_completed_at(c), start, now)
        row["invited"] += _in(c.created_at, start, now)
        if c.stage in PIPELINE:
            for s in c.visible_submissions:
                if s.status in WAITING_REVIEW:
                    row["awaiting_review"] += 1
                    d = _days(s.submitted_at, now)
                    if d is not None:
                        row["oldest_wait_days"] = max(row["oldest_wait_days"] or 0, round(d, 1))
    reviews = defaultdict(list)
    for c in candidates:
        for s in c.submissions:
            if s.reviewed_by_hr_id and _in(s.reviewed_at, start, now):
                reviews[s.reviewed_by_hr_id].append(_days(s.submitted_at, s.reviewed_at))
    # Every active HR / Manager shows, so spare capacity is visible too; so
    # does anyone else (e.g. a Super Admin) who reviewed forms in the period.
    ids = set(by_owner) | set(reviews) | {u.id for u in staff.values()
                                          if u.is_active and u.role in (StaffRole.HR.value,
                                                                        StaffRole.MANAGER.value)}
    out = []
    for i in ids:
        u = staff.get(i)
        row = by_owner[i]
        out.append({"staff_id": i, "name": u.name if u else "Unassigned",
                    "role": u.role if u else None, "is_active": bool(u and u.is_active),
                    **row, "reviews_done": len(reviews.get(i, [])),
                    "median_review_days": _med(reviews.get(i, []))})
    out.sort(key=lambda r: (-r["awaiting_review"], -r["active"], r["name"]))
    return out


def _events(c: Candidate, staff) -> list[dict]:
    """Everything that happened to one candidate, oldest first."""
    def who(i):
        return staff[i].name if i in staff else None

    ev = [{"at": _aware(c.created_at), "kind": "invited", "form": None,
           "text": "Invited", "by": who(c.created_by_hr_id)}]
    for s in _subs(c):
        name = _form_name(s.form_type)
        sent = _sent_at(c, s)
        if sent:
            ev.append({"at": sent, "kind": "sent", "form": s.form_type.value,
                       "text": f"{name} sent", "by": None})
        if s.submitted_at:
            ev.append({"at": _aware(s.submitted_at), "kind": "submitted", "form": s.form_type.value,
                       "text": f"{name} submitted by candidate", "by": None})
        if s.reviewed_at and s.status in (FormStatus.APPROVED, FormStatus.REJECTED):
            verb = "approved" if s.status == FormStatus.APPROVED else "rejected"
            ev.append({"at": _aware(s.reviewed_at), "kind": verb, "form": s.form_type.value,
                       "text": f"{name} {verb}", "by": who(s.reviewed_by_hr_id)})
    if _completed_at(c):
        ev.append({"at": _completed_at(c), "kind": "onboarded", "form": None,
                   "text": "All forms filled", "by": None})
    if _rejected_at(c):
        ev.append({"at": _rejected_at(c), "kind": "rejected_candidate", "form": None,
                   "text": "Candidate rejected", "by": None})
    ev = [e for e in ev if e["at"]]
    ev.sort(key=lambda e: e["at"])
    return ev


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("")
def dashboard(days: int = Query(90), db: Session = Depends(get_db),
              current: HRUser = Depends(get_current_master_admin)):
    if days not in PERIODS:
        raise HTTPException(status_code=400, detail=f"days must be one of {PERIODS}")
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=days) if days else None
    prev_start = start - timedelta(days=days) if days else None

    candidates = _load(db)
    staff = {u.id: u for u in db.query(HRUser).all()}
    cohort = [c for c in candidates if _in(c.created_at, start, now)]

    # ---- KPIs ----
    def count(fn, a, b):
        return sum(1 for c in candidates if _in(fn(c), a, b))

    onboarded = [c for c in candidates if _in(_completed_at(c), start, now)]
    decided = [c for c in cohort if c.stage in (CandidateStage.ONBOARDING_COMPLETE,
                                                 CandidateStage.REJECTED)]
    pipeline = [c for c in candidates if c.stage in PIPELINE]
    review_waits = [_days(s.submitted_at, now) for c in pipeline for s in c.visible_submissions
                    if s.status in WAITING_REVIEW]
    open_forms = sum(1 for c in pipeline for s in c.visible_submissions
                     if s.status == FormStatus.PENDING)
    stuck = sum(1 for c in pipeline if (_days(_last_activity(c), now) or 0) > STUCK_DAYS)
    kpis = {
        "invited": len(cohort),
        "invited_prev": count(lambda c: c.created_at, prev_start, start) if days else None,
        "onboarded": len(onboarded),
        "onboarded_prev": count(_completed_at, prev_start, start) if days else None,
        "rejected": count(_rejected_at, start, now),
        "success_rate_pct": _pct(sum(c.stage == CandidateStage.ONBOARDING_COMPLETE for c in decided),
                                 len(decided)),
        "decided_in_cohort": len(decided),
        "median_days_to_onboard": _med(_days(c.created_at, _completed_at(c)) for c in onboarded),
        "in_pipeline": len(pipeline),
        "awaiting_hr_review": len(review_waits),
        "overdue_reviews": sum(1 for d in review_waits if d is not None and d > REVIEW_SLA_DAYS),
        "open_with_candidate": open_forms,
        "stuck": stuck,
    }

    # ---- Cohort breakdowns ----
    states, cities = Counter(), Counter()
    unknown = 0
    for c in cohort:
        city, state = dashboard_geo.locate(c)
        if state:
            states[state] += 1
        if city:
            cities[city] += 1
        if not (city or state):
            unknown += 1
    sources = Counter((c.cif_details.source if c.cif_details and c.cif_details.source
                       else "Not given") for c in cohort if c.fills_cif)
    types = Counter(_type_label(c) for c in cohort)
    stages = Counter(STAGE_LABELS[c.stage] for c in cohort)

    def ranked(counter, top=None):
        items = counter.most_common(top)
        return [{"label": k, "count": v} for k, v in items]

    # ---- AI document checks and Zoho sync ----
    docs_q = db.query(Document.ai_status, Document.uploaded_at).all()
    ai = Counter((s or "NOT_CHECKED") for s, at in docs_q if _in(at, start, now))
    zoho_cols = ("zoho_record_id", "zoho_cand_record_id", "zoho_doc_record_id",
                 "zoho_ref_record_id", "zoho_decl_record_id", "zoho_od_record_id")
    err_cols = ("zoho_last_error", "zoho_cand_last_error", "zoho_doc_last_error",
                "zoho_ref_last_error", "zoho_decl_last_error", "zoho_od_last_error")
    zoho = {
        "pushed": sum(1 for c in candidates if any(getattr(c, k) for k in zoho_cols)),
        "with_error": sum(1 for c in candidates if any(getattr(c, k) for k in err_cols)),
        "onboarded_not_pushed": sum(1 for c in candidates
                                    if c.stage == CandidateStage.ONBOARDING_COMPLETE
                                    and not any(getattr(c, k) for k in zoho_cols)),
    }

    # ---- Activity (latest first) ----
    activity = []
    for c in candidates:
        for e in _events(c, staff):
            if _in(e["at"], start, now):
                activity.append({**e, "candidate_id": c.id, "candidate": c.name})
    activity.sort(key=lambda e: e["at"], reverse=True)

    attention = _attention(candidates, staff, now)
    return {
        "generated_at": now, "period_days": days,
        "thresholds": {"review_sla_days": REVIEW_SLA_DAYS, "candidate_nudge_days": CANDIDATE_NUDGE_DAYS,
                       "next_step_days": NEXT_STEP_DAYS, "stuck_days": STUCK_DAYS},
        "kpis": kpis,
        "trend": _trend(candidates, start, now),
        "funnel": _funnel(cohort),
        "turnaround": _turnaround(candidates, start, now),
        "locations": {"states": ranked(states), "cities": ranked(cities, 12),
                      "unknown": unknown, "total": len(cohort)},
        "sources": ranked(sources),
        "types": ranked(types),
        "stages": [{"label": STAGE_LABELS[s], "count": stages.get(STAGE_LABELS[s], 0)}
                   for s in STAGE_LABELS],
        "workload": _workload(candidates, staff, start, now),
        "attention": attention[:40], "attention_total": len(attention),
        "doc_checks": dict(ai),
        "zoho": zoho,
        "activity": activity[:80], "activity_total": len(activity),
    }


@router.get("/candidates/{candidate_id}/journey")
def journey(candidate_id: int, db: Session = Depends(get_db),
            current: HRUser = Depends(get_current_master_admin)):
    c = (db.query(Candidate).options(selectinload(Candidate.submissions))
           .filter(Candidate.id == candidate_id).first())
    if not c:
        raise HTTPException(status_code=404, detail="Candidate not found")
    staff = {u.id: u for u in db.query(HRUser).all()}
    now = datetime.now(timezone.utc)

    forms = []
    for s in _subs(c):
        sent = _sent_at(c, s)
        forms.append({"form": s.form_type.value, "label": _form_name(s.form_type),
                      "status": s.status.value, "sent_at": sent,
                      "submitted_at": _aware(s.submitted_at), "reviewed_at": _aware(s.reviewed_at),
                      "reviewed_by": staff[s.reviewed_by_hr_id].name
                      if s.reviewed_by_hr_id in staff else None,
                      "fill_days": _med([_days(sent, s.submitted_at)]),
                      "review_days": _med([_days(s.submitted_at, s.reviewed_at)]),
                      "review_notes": s.review_notes})

    events = _events(c, staff)
    for a in (db.query(StaffAuditLog)
                .filter(StaffAuditLog.target_type == "CANDIDATE",
                        StaffAuditLog.target_id == c.id).all()):
        events.append({"at": _aware(a.created_at), "kind": "staff",
                       "form": None, "text": a.detail or a.action.replace("_", " ").title(),
                       "by": a.actor_name})
    events = sorted((e for e in events if e["at"]), key=lambda e: e["at"])
    prev = None
    for e in events:
        e["gap_days"] = round(_days(prev, e["at"]), 2) if prev else None
        prev = e["at"]

    owner = staff.get(c.assigned_hr_id)
    end = _completed_at(c) or _rejected_at(c) or now
    return {"candidate_id": c.id, "name": c.name, "type": _type_label(c),
            "stage": STAGE_LABELS[c.stage], "owner": owner.name if owner else "Unassigned",
            "invited_at": _aware(c.created_at),
            "total_days": round(_days(c.created_at, end) or 0, 2),
            "finished": c.stage in (CandidateStage.ONBOARDING_COMPLETE, CandidateStage.REJECTED),
            "rejection_reason": c.rejection_reason,
            "forms": forms, "events": events}


# ---------------------------------------------------------------------------
# AI hiring report (agent INDUCTA-AG-05): group totals only, saved for later.
# ---------------------------------------------------------------------------

def _report_out(r: AIHiringReport, full: bool = True) -> dict:
    out = {"id": r.id, "created_at": _aware(r.created_at), "created_by": r.created_by_name,
           "period_days": r.period_days, "generated_by": r.generated_by, "model": r.model}
    body = json.loads(r.report)
    if full:
        out.update(body)
        out["facts"] = json.loads(r.facts)
    else:
        out["headline"] = (body.get("report") or {}).get("headline")
    return out


@router.post("/ai-report")
def create_ai_report(days: int = Query(90), db: Session = Depends(get_db),
                     current: HRUser = Depends(get_current_master_admin)):
    if days not in REPORT_PERIODS:
        raise HTTPException(status_code=400, detail=f"days must be one of {REPORT_PERIODS}")
    result = hiring_report.generate(db, days)
    row = AIHiringReport(
        created_by_id=getattr(current, "id", None), created_by_name=getattr(current, "name", None),
        period_days=days, generated_by=result["generated_by"], model=result["model"],
        facts=json.dumps(result["facts"], default=str),
        report=json.dumps({k: result[k] for k in ("report", "untraced_numbers", "note",
                                                 "section_titles")}, default=str))
    db.add(row)
    db.commit()
    db.refresh(row)
    return _report_out(row)


@router.get("/ai-reports")
def list_ai_reports(db: Session = Depends(get_db),
                    current: HRUser = Depends(get_current_master_admin)):
    rows = db.query(AIHiringReport).order_by(AIHiringReport.id.desc()).limit(50).all()
    return [_report_out(r, full=False) for r in rows]


@router.get("/ai-reports/{report_id}")
def get_ai_report(report_id: int, db: Session = Depends(get_db),
                  current: HRUser = Depends(get_current_master_admin)):
    r = db.get(AIHiringReport, report_id)
    if not r:
        raise HTTPException(status_code=404, detail="Report not found")
    return _report_out(r)


@router.get("/ai-reports/{report_id}/pdf")
def ai_report_pdf(report_id: int, db: Session = Depends(get_db),
                  current: HRUser = Depends(get_current_master_admin)):
    r = db.get(AIHiringReport, report_id)
    if not r:
        raise HTTPException(status_code=404, detail="Report not found")
    from app.services import hiring_report_pdf
    body = _report_out(r)
    return Response(content=hiring_report_pdf.build(body), media_type="application/pdf",
                    headers={"Content-Disposition":
                             f'attachment; filename="{hiring_report_pdf.filename(body)}"'})


@router.delete("/ai-reports/{report_id}")
def delete_ai_report(report_id: int, db: Session = Depends(get_db),
                     current: HRUser = Depends(get_current_master_admin)):
    r = db.get(AIHiringReport, report_id)
    if not r:
        raise HTTPException(status_code=404, detail="Report not found")
    db.delete(r)
    db.commit()
    return {"deleted": 1}


@router.delete("/ai-reports")
def delete_all_ai_reports(db: Session = Depends(get_db),
                          current: HRUser = Depends(get_current_master_admin)):
    n = db.query(AIHiringReport).delete()
    db.commit()
    return {"deleted": n}
