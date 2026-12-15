"""
Push one candidate into Zoho People — backs the HR portal's "Publish to Zoho
People" button (POST /hr/candidates/{id}/zoho/push).

This deliberately does not reimplement anything: it imports
integrations/zoho/zoho_client.py and export_zoho_payload.py as-is, so the
button, the CLI, and integrations/zoho/out/zoho_push.log agree on the payload
builder, the field map, the token cache, and the dedupe/audit logic. See
integrations/zoho/README.md before pointing this at a live form.

Safety, same as the CLI:
  * refuses to run at all unless ZOHO_CANDIDATE_WRITE_FORM is set — the
    read-only ZOHO_CANDIDATE_FORM is never used for a write (app/config.py);
  * first push per candidate inserts as a Zoho DRAFT; every push after that
    updates the same record (candidate.zoho_record_id), never a second insert;
  * before that first insert, a getRecords lookup on email — a hit, or a
    failed lookup, aborts rather than risk a duplicate (insertRecord has no
    dedupe of its own);
  * every request/response logged to integrations/zoho/out/zoho_push.log.
"""
import os
import re
import sys

_INTEGRATIONS_ZOHO = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..",
                 "integrations", "zoho"))
if _INTEGRATIONS_ZOHO not in sys.path:
    sys.path.insert(0, _INTEGRATIONS_ZOHO)

import zoho_client as _zc                                                 # noqa: E402
from export_zoho_payload import (CANDIDATE_MAP_FILE, DEFAULT_MAP_FILE,   # noqa: E402
                                 build_full_payload, collect_values, load_subforms)

from sqlalchemy.orm import Session                                       # noqa: E402

from app.config import settings                                          # noqa: E402
from app.models import Candidate                                         # noqa: E402

# Zoho's stock Candidate form names the email field Email_ID; the CLI's
# --email-field lets that be overridden per-org, which this button does not
# expose — fix here if a target form uses a different name.
EMAIL_FIELD = "Email_ID"

# The two Zoho forms HR can publish to, one button each. Each has its own
# .env setting (blank = button refuses), field map, and set of Candidate
# columns tracking its record - a push to one never touches the other's record.
#   confirmation -> Confirmation_Process_Form ("Candidate Information")
#   candidate    -> Zoho's "Candidate" form
TARGETS = {
    "confirmation": {"setting": "ZOHO_CANDIDATE_WRITE_FORM",
                     "map_file": DEFAULT_MAP_FILE, "prefix": "zoho_"},
    "candidate": {"setting": "ZOHO_CANDIDATE_PROFILE_WRITE_FORM",
                  "map_file": CANDIDATE_MAP_FILE, "prefix": "zoho_cand_"},
}

# "Added By" (AddedBy) is never sent: Zoho fills it with the account whose
# OAuth token made the call and rejects any written value (7075, read only).
# Pushes run on the pushing HR's own token (`actor`, see zoho_oauth.py), and
# the HR also goes into settings.ZOHO_PUSHED_BY_FIELD, an editable lookup
# into P_Employee written with their employee record id — the field the
# record's ownership and access rules rely on.
# Pushed By, like every other field, is only written when the form shows it
# to the pushing HR (see _form_fields), so it starts filling as soon as a Zoho
# admin adds it, without a restart.


class ZohoPushError(RuntimeError):
    """Message is safe to show HR as-is."""


def _network_message(exc: "_zc.ZohoUnreachable") -> str:
    """Wording for a push that never left this machine. Saying "Zoho rejected
    the push" here is actively misleading — Zoho never saw the request, and the
    fix is on the network side, not in the candidate's data."""
    return (f"Could not reach Zoho People from this server: {exc} "
            "The candidate's data is unchanged and safe — re-sync once the "
            "connection is back.")


_PERMISSION_HELP = (" Ask a Zoho People admin to grant your Zoho role this permission on the "
                    "form (Settings > Permissions / Data Sharing). The candidate's data is "
                    "unchanged.")


def _error_message(response, form: str, record_id: str | None,
                   prefix: str = "Zoho reported an error") -> str:
    """HR-facing text for an error response. Permission errors come from the
    pushing HR's own Zoho role, not from bad data, so they say so."""
    errors = (response.get("response") or {}).get("errors") if isinstance(response, dict) else None
    code = str(errors.get("code")) if isinstance(errors, dict) else ""
    message = str(errors.get("message")) if isinstance(errors, dict) else ""
    if code == "7040":
        # Another account added the record and this role only sees its own.
        return (f"Your Zoho account is not allowed to view Zoho record {record_id or ''} on "
                f"'{form}' — it was added by another Zoho user, and your Zoho role only sees "
                "records you added. Ask a Zoho People admin to give your role View/Edit access "
                "to all records on this form (Settings > Data Sharing / Permissions), or have "
                "the HR who added it publish. The candidate's data is unchanged.")
    if code == "7038":
        return f"Your Zoho account is not allowed to add records to '{form}'." + _PERMISSION_HELP
    if "permission denied" in message.lower():
        return f"Zoho denied your account on '{form}': {message}." + _PERMISSION_HELP
    return f"{prefix}: {str(response)[:600]}"


_FIELDS_CACHE: dict = {}          # (token, form) -> (fetched_at, fields)
_FIELDS_TTL_SECONDS = 15 * 60


def _form_fields(token, form: str) -> set[str]:
    """API names of the fields `form` shows to the token's account. Zoho
    hides fields the account's role has no permission on, and a write that
    names one fails outright (7013 "Field name ... is invalid").

    Cached per token + form for 15 minutes: the components call is often the
    slowest request of a push, and a form's layout rarely changes."""
    import time
    hit = _FIELDS_CACHE.get((token, form))
    if hit and time.monotonic() - hit[0] < _FIELDS_TTL_SECONDS:
        return set(hit[1])
    fields = _fetch_form_fields(token, form)
    _FIELDS_CACHE[(token, form)] = (time.monotonic(), frozenset(fields))
    return fields


def _fetch_form_fields(token, form: str) -> set[str]:
    try:
        components = _zc.api("GET", f"forms/{form}/components", token=token)
    except _zc.ZohoUnreachable as exc:
        raise ZohoPushError(_network_message(exc)) from exc
    except _zc.ZohoError as exc:
        raise ZohoPushError(f"Could not read the fields of Zoho form '{form}': {exc}") from exc

    fields = set()

    def walk(node):
        if isinstance(node, dict):
            label = node.get("labelname") or node.get("labelName")
            if label:
                fields.add(label)
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(components)
    if not fields:
        raise ZohoPushError(f"Your Zoho account cannot see any fields of '{form}'."
                            + _PERMISSION_HELP)
    return fields


def _drop_hidden(fields: set[str], payload: dict, files: list | None = None) -> list[str]:
    """Remove the payload keys and uploads `fields` (see _form_fields) does
    not include, so one hidden field doesn't sink the whole push. Returns
    what was left out, for HR to see."""
    hidden = sorted(k for k in payload if k not in fields)
    for key in hidden:
        del payload[key]
    if files is not None:
        hidden += sorted(f[0] for f in files if f[0] not in fields)
        files[:] = [f for f in files if f[0] in fields]
    if hidden and not payload and not files:
        raise ZohoPushError("Nothing to push: your Zoho role cannot see any of the fields "
                            f"this form writes ({', '.join(hidden)})." + _PERMISSION_HELP)
    return hidden


def _delete_denied(response) -> bool:
    """True when Zoho refused a table-row delete for lack of permission
    (7338 "You are not allowed to delete record in ... tabular section")."""
    body = response.get("response", response) if isinstance(response, dict) else {}
    errors = body.get("errors") if isinstance(body, dict) else None
    if isinstance(errors, dict):
        return str(errors.get("code")) == "7338" or "not allowed to delete" in str(errors).lower()
    return "not allowed to delete" in str(response).lower()


def _hidden_note(hidden: list[str]) -> str:
    return (f" Not sent, because your Zoho role cannot see these fields: {', '.join(hidden)}."
            " A Zoho People admin can grant your role access to them, then re-sync."
            if hidden else "")


def _add_pushed_by(fields: set[str], payload: dict, employee_record_id: str) -> str:
    """Put the pushing HR's P_Employee record id into the Pushed By field when
    `fields` has one. Returns "linked", "no_field" or "no_employee_id" (admin
    mode only: an HR without an Employee ID)."""
    field = settings.ZOHO_PUSHED_BY_FIELD
    if not field or field not in fields:
        return "no_field"
    if not employee_record_id:
        return "no_employee_id"
    payload[field] = employee_record_id
    return "linked"


def read_added_by(token, form: str, record_id: str) -> str | None:
    """Zoho's Added By on a record, read back after a push to confirm it names
    the HR whose token wrote it. Best effort: None if it cannot be read."""
    try:
        record = _zc.get_record(token, form, record_id)
    except _zc.ZohoError:
        return None
    for key, value in record.items():
        if key.replace("_", "").lower() == "addedby" and value:
            return str(value)[:255]
    return None


def push_candidate(db: Session, candidate: Candidate, target: str = "confirmation",
                   *, actor) -> dict:
    """Insert (first call) or update (every call after) this candidate's Zoho
    People record on the form `target` names (see TARGETS). `actor` is the
    pushing HR's zoho_oauth.ZohoActor. Returns
    {"record_id", "status", "fields_pushed", "fields_unmapped"}. Raises
    ZohoPushError on anything that stops the push — the caller is expected
    to surface str(exc) to HR and move on."""
    cfg = TARGETS[target]
    form = getattr(settings, cfg["setting"])
    if not form:
        raise ZohoPushError(
            f"Zoho push is not configured: set {cfg['setting']} in .env to "
            "the exact Zoho form (formLinkName) this button should write to, once "
            "the payload has round-tripped against it via the CLI.")

    payload, tabular, _skipped, unmapped, subform_counts = build_full_payload(
        db, candidate, map_file=cfg["map_file"])
    if not payload:
        raise ZohoPushError(
            "Nothing to push — field_map.json has no mapped field with a value yet.")

    email = candidate.email or collect_values(db, candidate).get("email") or ""
    if not email:
        raise ZohoPushError("Candidate has no email on record — Zoho's duplicate check needs one.")

    # Some file-upload fields (e.g. the profile picture) are mandatory on the
    # Zoho form — attach whatever's mapped in field_map.json's "files" map so
    # the insert doesn't fail on a missing mandatory upload.
    files, _files_unmapped, files_missing = _zc.load_candidate_documents(
        candidate.id, _zc.load_file_map(cfg["map_file"]))
    # Two local documents can share one Zoho field (Candidate form: profile
    # picture and passport photo -> Photo). Upload only one; the last in key
    # order wins, matching what the dict merge in upload_files would keep.
    files = list({f[0]: f for f in files}.values())
    if files_missing:
        raise ZohoPushError(
            "Cannot push: these documents are mapped for Zoho but missing from the "
            f"server's uploads folder: {', '.join(files_missing)}.")

    token = actor.token   # the pushing HR's own token (app/services/zoho_oauth.py)

    fields = _form_fields(token, form)
    hidden = _drop_hidden(fields, payload, files)
    pushed_by_status = _add_pushed_by(fields, payload, actor.employee_record_id)

    record_id = getattr(candidate, cfg["prefix"] + "record_id")
    if not record_id:
        try:
            existing = _zc.find_by_email(token, form, email, EMAIL_FIELD)
        except _zc.ZohoUnreachable as exc:
            raise ZohoPushError(_network_message(exc)) from exc
        except _zc.ZohoError as exc:
            raise ZohoPushError(
                f"Duplicate check against Zoho failed, refusing to insert: {exc}") from exc
        if len(existing) > 1:
            raise ZohoPushError(
                f"{len(existing)} records for {email} already exist on '{form}'. "
                "Remove the duplicates in Zoho first, then publish again.")
        if existing:
            # The record Zoho already has for this email is this candidate's:
            # link it and overwrite it below (its table rows are replaced too).
            record_id = _hit_id(existing[0])
            if not record_id:
                raise ZohoPushError(f"Could not read the id of the existing Zoho record: "
                                    f"{str(existing[0])[:400]}")

    # Tabular columns in inputData always APPEND rows, so a re-sync would
    # duplicate every table. For sections the map marks with a section id,
    # the rows already there are deleted BEFORE the update, so the record ends
    # up mirroring the portal. A role that may not delete table rows (7338)
    # makes the delete fail with nothing changed; those tables are then left
    # as they are and not re-sent, rather than duplicated. Read failures abort
    # before anything is written.
    subforms = load_subforms(cfg["map_file"])
    replace_sections = {cfg_s["_zoho_section_id"]: cfg_s
                        for cfg_s in subforms.values() if cfg_s.get("_zoho_section_id")}
    old_rows = {}
    if record_id and replace_sections:
        try:
            existing_record = _zc.get_record(token, form, record_id)
        except _zc.ZohoUnreachable as exc:
            raise ZohoPushError(_network_message(exc)) from exc
        except _zc.ZohoError as exc:
            raise ZohoPushError(f"Could not read the existing Zoho record before updating it: {exc}") from exc
        old_rows = {sec: _zc.tabular_row_ids(existing_record, cfg_s.get("_zoho_section_display", ""))
                    for sec, cfg_s in replace_sections.items()}
        old_rows = {sec: ids for sec, ids in old_rows.items() if ids}

    kept_tables = []
    if old_rows:
        try:
            cleanup = _zc.delete_tabular_rows(token, form, record_id, old_rows, draft=True)
        except _zc.ZohoUnreachable as exc:
            raise ZohoPushError(_network_message(exc)) from exc
        except _zc.ZohoError as exc:
            cleanup = {"error": str(exc)}
        _zc.log("push.tabular_cleanup", source="hr-portal", target=target, form=form,
                candidate_id=candidate.id, deleted={s: len(i) for s, i in old_rows.items()},
                response=cleanup)
        if "error" in cleanup or _zc.has_errors(cleanup):
            if not _delete_denied(cleanup):
                raise ZohoPushError("Could not remove the record's previous table rows, so "
                                    "nothing was updated. Re-sync again: "
                                    f"{str(cleanup)[:400]}")
            for sec in old_rows:
                cfg_s = replace_sections[sec]
                kept_tables.append(cfg_s.get("_zoho_section_display") or cfg_s.get("_zoho_section", sec))
                for column in (cfg_s.get("map") or {}).values():
                    payload.pop(column, None)

    # The record is written as a Zoho DRAFT: a non-draft write enforces every
    # mandatory field on the form, including ones no local data answers
    # (error 7052). As a draft it lands valid and editable for HR.
    # Education/employment rows ARE sent — they ride inside inputData as
    # column arrays, which build_full_payload has already merged in.
    _zc.log("push.request", source="hr-portal", target=target, form=form, candidate_id=candidate.id,
            email=email, record_id=record_id, fields=len(payload),
            files=[f[0] for f in files], tabular_rows=subform_counts)
    # Old table rows already deleted above are only restored by a successful update.
    rows_gone = (" Its previous Education/Experience rows were already removed; re-sync "
                 "to put them back." if old_rows and not kept_tables else "")
    try:
        response = (_zc.update_record(token, form, record_id, payload, files=files, draft=True)
                    if record_id
                    else _zc.insert_record(token, form, payload, draft=True, files=files))
    except _zc.ZohoUnreachable as exc:
        _zc.log("push.error", source="hr-portal", form=form, candidate_id=candidate.id,
                reason="unreachable", message=str(exc))
        raise ZohoPushError(_network_message(exc) + rows_gone) from exc
    except _zc.ZohoError as exc:
        _zc.log("push.error", source="hr-portal", form=form, candidate_id=candidate.id,
                message=str(exc))
        raise ZohoPushError(f"Zoho rejected the push: {exc}{rows_gone}") from exc

    _zc.log("push.response", source="hr-portal", form=form, candidate_id=candidate.id,
            response=response)
    if _zc.has_errors(response):
        raise ZohoPushError(_error_message(
            response, form, record_id,
            "Zoho reported an error — it usually names the offending field") + rows_gone)

    new_id = record_id or _zc.record_id_from(response)
    if not new_id:
        raise ZohoPushError(f"Zoho did not return a record id: {str(response)[:600]}")

    return {
        "record_id": new_id,
        "form": form,
        # Always a draft in Zoho for now (see the tabular note above).
        "status": "DRAFT",
        "fields_pushed": len(payload),
        "fields_unmapped": len(unmapped),
        "tabular_columns": len(tabular),
        "tabular_rows": sum(subform_counts.values()),
        "pushed_by": pushed_by_status,
        "hidden_fields": hidden,
        "kept_tables": kept_tables,
    }


# "Documents Collection - Trainee" — the Reference Check PDF goes into its
# Reference_check file field; the record is matched on Candidate_Email_ID.
REF_EMAIL_FIELD = "Candidate_Email_ID"
REF_NAME_FIELD = "Candidate_Name"
REF_FILE_FIELD = "Reference_check"


def push_reference_check(candidate: Candidate, *, actor) -> dict:
    """Upload the generated Reference Check PDF (app/services/reference_pdf.py)
    to ZOHO_REFERENCE_CHECK_WRITE_FORM. Updates the record already linked to
    this candidate, else the one Zoho has for their email, else inserts one.
    Returns {"record_id", "status", "created"}; raises ZohoPushError."""
    form = settings.ZOHO_REFERENCE_CHECK_WRITE_FORM
    if not form:
        raise ZohoPushError("Zoho push is not configured: set "
                            "ZOHO_REFERENCE_CHECK_WRITE_FORM in .env.")
    from app.services import reference_pdf
    reason = reference_pdf.not_ready_reason(candidate)
    if reason:
        raise ZohoPushError(reason)
    email = candidate.email or ""
    if not email:
        raise ZohoPushError("Candidate has no email on record — Zoho's duplicate check needs one.")

    pdf = reference_pdf.build(candidate)
    # The CIF full name, not the (often first-name-only) name HR typed in.
    name = ((candidate.profile.full_name if candidate.profile else None)
            or candidate.name or "").strip()
    safe = "".join(ch if ch.isalnum() else "_" for ch in (name or "candidate")).strip("_")
    filename = f"Referee_Check_{safe or candidate.id}.pdf"

    token = actor.token   # the pushing HR's own token (app/services/zoho_oauth.py)

    record_id = candidate.zoho_ref_record_id
    if not record_id and candidate.zoho_doc_form == form:
        # The Documents push already created this candidate's record there.
        record_id = candidate.zoho_doc_record_id
    if not record_id:
        try:
            existing = _zc.find_by_email(token, form, email, REF_EMAIL_FIELD)
        except _zc.ZohoUnreachable as exc:
            raise ZohoPushError(_network_message(exc)) from exc
        except _zc.ZohoError as exc:
            raise ZohoPushError(
                f"Duplicate check against Zoho failed, refusing to insert: {exc}") from exc
        if len(existing) > 1:
            raise ZohoPushError(
                f"{len(existing)} records for {email} already exist on '{form}'. "
                "Remove the duplicates in Zoho first, then publish again.")
        if existing:
            # getRecords keys each hit by its record id: [{"<id>": [{fields}]}]
            hit = existing[0] if isinstance(existing[0], dict) else {}
            record_id = next((str(k) for k in hit if str(k).isdigit()), "")
            if not record_id:
                raise ZohoPushError(f"Could not read the id of the existing Zoho record: "
                                    f"{str(existing[0])[:400]}")

    # The PDF is uploaded straight from memory: no temp file, since
    # tempfile hangs on this machine (its temp dir refuses new files and
    # Python retries effectively forever).
    files = [(REF_FILE_FIELD, filename, "application/pdf", pdf)]
    # The name is always (re)written so records created with a short name
    # get corrected; a new record also gets the email it is matched on.
    payload = {REF_NAME_FIELD: name} if record_id else {REF_EMAIL_FIELD: email, REF_NAME_FIELD: name}
    fields = _form_fields(token, form)
    hidden = _drop_hidden(fields, payload, files)
    pushed_by_status = _add_pushed_by(fields, payload, actor.employee_record_id)
    _zc.log("push.request", source="hr-portal", target="reference_check", form=form,
            candidate_id=candidate.id, email=email, record_id=record_id, files=[REF_FILE_FIELD])
    try:
        response = (_zc.update_record(token, form, record_id, payload, files=files)
                    if record_id
                    else _zc.insert_record(token, form, payload, files=files))
    except _zc.ZohoUnreachable as exc:
        _zc.log("push.error", source="hr-portal", form=form, candidate_id=candidate.id,
                reason="unreachable", message=str(exc))
        raise ZohoPushError(_network_message(exc)) from exc
    except _zc.ZohoError as exc:
        _zc.log("push.error", source="hr-portal", form=form, candidate_id=candidate.id,
                message=str(exc))
        raise ZohoPushError(f"Zoho rejected the push: {exc}") from exc

    _zc.log("push.response", source="hr-portal", form=form, candidate_id=candidate.id,
            response=response)
    if _zc.has_errors(response):
        raise ZohoPushError(_error_message(response, form, record_id))

    new_id = record_id or _zc.record_id_from(response)
    if not new_id:
        raise ZohoPushError(f"Zoho did not return a record id: {str(response)[:600]}")
    return {"record_id": new_id, "form": form, "status": "SYNCED", "created": not record_id,
            "pushed_by": pushed_by_status, "hidden_fields": hidden}


# "Documents Collection" (Experienced) / "Documents Collection - Trainee"
# (Fresher): every Document Collection upload plus the portal's own CIF,
# Declaration and (Trainee) Reference Check PDFs. See field_map_documents.json.
DOCS_MAP_FILE = os.path.join(_INTEGRATIONS_ZOHO, "field_map_documents.json")


def _docs_map() -> dict:
    import json
    with open(DOCS_MAP_FILE, encoding="utf-8") as fh:
        return json.load(fh)


def _generated_pdf(kind: str):
    """(filename stem, builder module) for a PDF the portal generates."""
    from app.services import cif_pdf, declaration_pdf, reference_pdf
    return {"cif": ("CIF", cif_pdf), "declaration": ("Declaration", declaration_pdf),
            "reference_check": ("Referee_Check", reference_pdf)}[kind]


def documents_target(candidate: Candidate) -> tuple[str, dict]:
    """(form, per-form map entry) for this candidate's Documents Collection
    form, or ZohoPushError when the candidate type has none."""
    entry = _docs_map()["forms"].get(candidate.doc_variant) if candidate.fills_cif else None
    if entry is None:
        raise ZohoPushError("Only Permanent, Fresher / Trainee and Full Time Consultant candidates have a Zoho "
                            "Documents Collection form.")
    form = getattr(settings, entry["_setting"])
    if not form:
        raise ZohoPushError(f"Zoho push is not configured: set {entry['_setting']} in .env.")
    return form, entry


def documents_files(candidate: Candidate, entry: dict) -> tuple[list, list, list]:
    """(files, skipped, missing): files are (zoho_field, filename, ctype,
    path-or-bytes) ready for upload_files; skipped names generated PDFs that
    are not ready yet; missing are uploads whose file is gone from disk."""
    from app.utils.file_storage import upload_path
    latest = {}
    for doc in sorted(candidate.documents, key=lambda d: d.id or 0):
        latest[doc.field_key] = doc
    files, missing = [], []
    for zoho_field, keys in _docs_map()["files"].items():
        doc = next((latest[k] for k in keys if k in latest), None)
        if doc is None:
            continue
        path = upload_path(doc.stored_filename)
        if not os.path.exists(path):
            missing.append(doc.field_key)
            continue
        files.append((zoho_field, doc.original_filename,
                      doc.content_type or "application/octet-stream", path))

    name = ((candidate.profile.full_name if candidate.profile else None)
            or candidate.name or "").strip()
    safe = "".join(ch if ch.isalnum() else "_" for ch in (name or "candidate")).strip("_")
    skipped = []
    for zoho_field, kind in entry.get("generated", {}).items():
        if kind == "declaration" and not declaration_pending(candidate):
            continue   # nothing declared pending: no Declaration to attach
        stem, builder = _generated_pdf(kind)
        reason = builder.not_ready_reason(candidate)
        if reason:
            skipped.append(f"{stem.replace('_', ' ')} PDF ({reason})")
            continue
        # Built in memory: tempfile hangs on this machine.
        files.append((zoho_field, f"{stem}_{safe or candidate.id}.pdf", "application/pdf",
                      builder.build(candidate)))
    return files, skipped, missing


# Each candidate's Pre_Induction_Procedure record (Pre-Induction ID e.g.
# PRECND2236 is a Zoho AutoNumber). The Documents Collection record links to
# it through a lookup that takes its record id (per-form name:
# pre_induction_field in the docs map). When none exists for the email, the
# Documents push creates it first from what HR enters in the portal's
# Pre-Induction popup (pre_induction_form), then the linked Documents record.
PRE_INDUCTION_FORM = "Pre_Induction_Procedure"
PRE_INDUCTION_EMAIL_FIELD = "Mail_ID"
PRE_INDUCTION_ID_FIELD = "Pre_Induction_ID"
PRE_INDUCTION_PHOTO_FIELD = "Photo"
PRE_INDUCTION_PHOTO_KEYS = ("passport_size_photo", "profile_picture")

# Fields HR fills in the popup, in display order. Zoho's API refused a
# record without the starred ones (insertRecord 7052, 2026-11-23); the rest
# are mandatory on Zoho's own form, or needed by some choices (RRF Reference
# for "Regular (RRF)", Reason for "Internal"). Labels, types and options are
# read live from the form. First / Last Name, Mail ID, Contact Number,
# Blood Group, Address and Photo come from the candidate's own data.
PRE_INDUCTION_HR_FIELDS = (
    "Date_of_Joining", "Designation", "Department", "business_unit1", "Reporting_Manager",
    "Functional_Head", "HR_Incharge", "Employment_Type", "Category", "Recruitment_Type",
    "RRF_Reference", "Reason", "Onboarding_From_Office", "Laptop_Required", "Cab_Required",
    "Training_Applicable", "Emergency_Contact_Number", "Blood_Group",
)
PRE_INDUCTION_REQUIRED = {
    "Date_of_Joining", "Designation", "Department", "business_unit1", "Reporting_Manager",
    "Functional_Head", "HR_Incharge", "Employment_Type", "Category", "Recruitment_Type",
    "Onboarding_From_Office", "Laptop_Required", "Cab_Required", "Training_Applicable",
    "Emergency_Contact_Number", "Blood_Group",
}
_PRE_COMPONENTS_CACHE: dict = {}   # token -> (fetched_at, {labelname: component})


def _pre_induction_components(token) -> dict:
    """{labelname: component dict} of the Pre_Induction_Procedure form, as
    the token's account sees it. Cached like _form_fields."""
    import time
    hit = _PRE_COMPONENTS_CACHE.get(token)
    if hit and time.monotonic() - hit[0] < _FIELDS_TTL_SECONDS:
        return hit[1]
    try:
        raw = _zc.api("GET", f"forms/{PRE_INDUCTION_FORM}/components", token=token)
    except _zc.ZohoUnreachable as exc:
        raise ZohoPushError(_network_message(exc)) from exc
    except _zc.ZohoError as exc:
        raise ZohoPushError(f"Could not read the Zoho Pre-Induction form: {exc}") from exc
    comps = {}

    def walk(node):
        if isinstance(node, dict):
            if node.get("labelname"):
                comps[node["labelname"]] = node
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(raw)
    if not comps:
        raise ZohoPushError("Your Zoho account cannot see the Pre-Induction form."
                            + _PERMISSION_HELP)
    _PRE_COMPONENTS_CACHE[token] = (time.monotonic(), comps)
    return comps


def _component_options(comp: dict) -> list[dict]:
    """[{"id", "label"}]: a lookup's option id is the record id Zoho wants;
    a picklist's is its value."""
    opts = comp.get("Options") or {}
    if not isinstance(opts, dict):
        return []
    out = []
    for opt in opts.values():
        if isinstance(opt, dict):
            out.append({"id": str(opt.get("Id") or ""), "label": str(opt.get("Value") or "")})
        else:
            out.append({"id": str(opt), "label": str(opt)})
    return sorted((o for o in out if o["id"]), key=lambda o: o["label"].lower())


def _pre_induction_defaults() -> dict:
    """ZOHO_PRE_INDUCTION_DEFAULTS: a JSON object {field: value} — lookup
    record ids (as in the Zoho team's rec.insert("Consultant_Name": <id>))
    or exact picklist values. Bad JSON counts as no defaults."""
    import json
    try:
        data = json.loads(settings.ZOHO_PRE_INDUCTION_DEFAULTS or "{}")
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _split_name(candidate: Candidate) -> tuple[str, str]:
    """(First_Name, Last_Name); a one-word name repeats as the last name,
    because Zoho requires both."""
    parts = _candidate_name(candidate).split()
    if not parts:
        return "", ""
    return (" ".join(parts[:-1]) or parts[0]), parts[-1]


def _match_option(value: str, options: list[dict]) -> str:
    """The option id whose label matches `value` ignoring case, spaces and
    "ve" (CIF "B+" -> Zoho "B +ve"), else ""."""
    def norm(s):
        s = str(s or "").lower().replace(" ", "").replace("ve", "")
        return s.replace("positive", "+").replace("negative", "-")
    want = norm(value)
    if not want:
        return ""
    return next((o["id"] for o in options if norm(o["label"]) == want), "")


def _candidate_prefill(candidate: Candidate, comps: dict) -> dict:
    """Popup values the portal already knows for this candidate."""
    profile = candidate.profile
    cif = candidate.cif_details
    out = {}
    if profile and profile.emergency_contact_number:
        out["Emergency_Contact_Number"] = profile.emergency_contact_number.strip()
    if cif and cif.blood_group and "Blood_Group" in comps:
        match = _match_option(cif.blood_group, _component_options(comps["Blood_Group"]))
        if match:
            out["Blood_Group"] = match
    category = {"EXPERIENCED": "Experienced", "FRESHER": "Fresher"}.get(
        candidate.candidate_type.value)
    if category:
        out["Category"] = category
    return out


def pre_induction_form(token, candidate: Candidate) -> dict:
    """What the HR popup shows: {"fields": [{name, label, type, required,
    options, value}], "candidate": {what the portal fills itself}}. Values:
    the candidate's own data, else ZOHO_PRE_INDUCTION_DEFAULTS."""
    comps = _pre_induction_components(token)
    defaults = _pre_induction_defaults()
    prefill = _candidate_prefill(candidate, comps)
    fields = []
    for name in PRE_INDUCTION_HR_FIELDS:
        comp = comps.get(name)
        if comp is None:
            continue   # hidden from this HR's Zoho role
        kind = {"Lookup": "select", "Picklist": "select", "BloodGroup": "select",
                "Date": "date", "Text_Area": "textarea"}.get(comp.get("comptype"), "text")
        fields.append({
            "name": name, "label": comp.get("displayname") or name, "type": kind,
            "required": False,   # all optional; blanks save a draft
            "options": _component_options(comp) if kind == "select" else [],
            "value": prefill.get(name) or defaults.get(name, ""),
        })
    first, last = _split_name(candidate)
    profile = candidate.profile
    return {"fields": fields, "candidate": {
        "First_Name": first, "Last_Name": last,
        "Personal_Number": "".join(ch for ch in ((profile.contact_number if profile else "")
                                                  or "") if ch.isdigit()),
        "Address": ((profile.current_address or profile.permanent_address or "")
                    if profile else "").strip(),
        "photo": bool(_pre_induction_photo(candidate)),
    }}


def _pre_induction_photo(candidate: Candidate):
    """(Photo, filename, ctype, path) from the candidate's photo upload, or None."""
    from app.utils.file_storage import upload_path
    latest = {}
    for doc in sorted(candidate.documents, key=lambda d: d.id or 0):
        latest[doc.field_key] = doc
    for key in PRE_INDUCTION_PHOTO_KEYS:
        doc = latest.get(key)
        if doc is not None and os.path.exists(upload_path(doc.stored_filename)):
            return (PRE_INDUCTION_PHOTO_FIELD, doc.original_filename,
                    doc.content_type or "application/octet-stream",
                    upload_path(doc.stored_filename))
    return None


def create_pre_induction(token, candidate: Candidate, email: str,
                         values: dict | None = None) -> tuple[str, bool]:
    """Insert the Pre_Induction_Procedure record for `email`: name, mail and
    what the portal knows (contact, address, blood group, category,
    emergency contact, photo), plus ZOHO_PRE_INDUCTION_DEFAULTS and any
    `values` given. Sent with skipMandatoryFields, so it is a normal,
    linkable record without DOJ, Designation etc.; Zoho still demands
    Reporting_Manager (2026-11-24), which defaults from .env. Returns
    (record id, False) — never a draft: a lookup cannot point at a draft
    (7016)."""
    payload, files, comps = _pre_induction_payload(token, candidate, email, values)
    return _insert_pre_induction(token, candidate, email, payload, files), False


def _pre_induction_payload(token, candidate: Candidate, email: str, values: dict | None):
    """(payload, files, components) for a Pre_Induction_Procedure write."""
    comps = _pre_induction_components(token)
    merged = {**_pre_induction_defaults(), **_candidate_prefill(candidate, comps)}
    merged.update({k: str(v).strip() for k, v in (values or {}).items()
                   if k in PRE_INDUCTION_HR_FIELDS and str(v or "").strip()})
    values = {k: v for k, v in merged.items() if k in PRE_INDUCTION_HR_FIELDS and v}
    if not values.get("Reporting_Manager"):
        raise ZohoPushError("Zoho needs a Reporting Manager to create the Pre-Induction record: "
                            "set \"Reporting_Manager\" (a Zoho employee record id) in "
                            "ZOHO_PRE_INDUCTION_DEFAULTS in .env.")
    for name, value in list(values.items()):
        comp = comps.get(name) or {}
        if comp.get("comptype") in ("Picklist", "BloodGroup"):
            if value not in {o["id"] for o in _component_options(comp)}:
                del values[name]   # a stale default must not sink the push
    if "Date_of_Joining" in values:
        values["Date_of_Joining"] = _zoho_date(values["Date_of_Joining"])

    info = pre_induction_form(token, candidate)["candidate"]
    payload = {"First_Name": info["First_Name"], "Last_Name": info["Last_Name"],
               PRE_INDUCTION_EMAIL_FIELD: email, **values}
    if info["Personal_Number"]:
        payload["Personal_Number"] = info["Personal_Number"]
    # Not Address: it is the cab-pickup address (with Mode / Shift_Time);
    # Zoho accepts it and saves nothing unless Cab_Required is Yes (2026-11-24).
    if not payload["First_Name"]:
        raise ZohoPushError("The candidate has no name on record for the Pre-Induction form.")
    photo = _pre_induction_photo(candidate)
    files = [photo] if photo else []
    _drop_hidden(set(comps), payload, files)
    return payload, files, comps


def _insert_pre_induction(token, candidate: Candidate, email: str, payload: dict,
                          files: list) -> str:
    _zc.log("push.request", source="hr-portal", target="pre_induction", form=PRE_INDUCTION_FORM,
            candidate_id=candidate.id, email=email, fields=sorted(payload),
            files=[f[0] for f in files])
    try:
        response = _zc.insert_record(token, PRE_INDUCTION_FORM, payload, files=files,
                                     skip_mandatory=True)
    except _zc.ZohoUnreachable as exc:
        raise ZohoPushError(_network_message(exc)) from exc
    except _zc.ZohoError as exc:
        raise ZohoPushError(f"Zoho rejected the Pre-Induction record: {exc}") from exc
    _zc.log("push.response", source="hr-portal", form=PRE_INDUCTION_FORM,
            candidate_id=candidate.id, response=response)
    if _zc.has_errors(response):
        errors = (response.get("response") or {}).get("errors")
        if isinstance(errors, dict) and isinstance(errors.get("message"), dict):
            errors = [errors]
        if isinstance(errors, list):   # field errors, e.g. 7052 "... is required"
            texts = [" ".join(str(v) for v in e["message"].values())
                     if isinstance(e, dict) and isinstance(e.get("message"), dict)
                     else str(e.get("message") if isinstance(e, dict) else e) for e in errors]
            raise ZohoPushError("Zoho refused the Pre-Induction record: "
                                + "; ".join(t.strip() for t in texts if t.strip()))
        raise ZohoPushError(_error_message(response, PRE_INDUCTION_FORM, None,
                                           "Zoho refused the Pre-Induction record"))
    new_id = _zc.record_id_from(response)
    if not new_id:
        raise ZohoPushError(f"Zoho did not return the Pre-Induction record id: {str(response)[:600]}")
    return new_id


# Filled on an existing Pre-Induction record only where Zoho has it blank.
PRE_INDUCTION_FILL_FIELDS = ("Personal_Number", "Blood_Group", "Emergency_Contact_Number",
                             "Category")


def fill_pre_induction(token, candidate: Candidate, record_id: str, row: dict,
                       email: str) -> list[str]:
    """Write the portal's photo, contact number, blood group,
    emergency contact and category onto an existing Pre-Induction record
    where it has none; never overwrites. Returns the fields written. Raises
    ZohoPushError."""
    payload, files, comps = _pre_induction_payload(token, candidate, email, None)
    def blank(key):
        return not str(row.get(key) or "").strip()
    fill = {k: v for k, v in payload.items() if k in PRE_INDUCTION_FILL_FIELDS and blank(k)}
    files = [f for f in files if blank(f[0])]
    if not fill and not files:
        return []
    _zc.log("push.request", source="hr-portal", target="pre_induction_fill",
            form=PRE_INDUCTION_FORM, candidate_id=candidate.id, record_id=record_id,
            fields=sorted(fill), files=[f[0] for f in files])
    try:
        response = _zc.update_record(token, PRE_INDUCTION_FORM, record_id, fill, files=files,
                                     skip_mandatory=True)
    except _zc.ZohoUnreachable as exc:
        raise ZohoPushError(_network_message(exc)) from exc
    except _zc.ZohoError as exc:
        raise ZohoPushError(str(exc)) from exc
    _zc.log("push.response", source="hr-portal", form=PRE_INDUCTION_FORM,
            candidate_id=candidate.id, response=response)
    if _zc.has_errors(response):
        raise ZohoPushError(str(response)[:400])
    return sorted(fill) + [f[0] for f in files]


def _hit_row(hit) -> dict:
    """The field dict of one getRecords hit ({"<id>": [{fields}]})."""
    rows = (hit if isinstance(hit, dict) else {}).get(_hit_id(hit)) or [{}]
    if isinstance(rows, list):
        return rows[0] if rows and isinstance(rows[0], dict) else {}
    return rows if isinstance(rows, dict) else {}


def _is_draft(hit) -> bool:
    """getRecords returns the account's own drafts too, marked
    ApprovalStatus "Drafts" (seen 2026-11-24); a lookup cannot point at one."""
    return str(_hit_row(hit).get("ApprovalStatus") or "").strip().lower() == "drafts"


def _one_by_email(token, form: str, email: str, field: str, what: str):
    """The single non-draft hit on `form` whose `field` is `email`, or None.
    Several hits or a failed search raise ZohoPushError — never guesses."""
    try:
        hits = _zc.find_by_email(token, form, email, field)
    except _zc.ZohoUnreachable as exc:
        raise ZohoPushError(_network_message(exc)) from exc
    except _zc.ZohoError as exc:
        raise ZohoPushError(f"Could not search {what} ('{form}') by email: {exc}") from exc
    hits = [h for h in hits if not _is_draft(h)]
    if len(hits) > 1:
        raise ZohoPushError(f"{len(hits)} {what} records have the email {email}; "
                            "fix the duplicates in Zoho first.")
    if hits and not _hit_id(hits[0]):
        raise ZohoPushError(f"Could not read the id of the {what} record: {str(hits[0])[:400]}")
    return hits[0] if hits else None


def _candidate_name(candidate: Candidate) -> str:
    """The CIF full name, not the (often first-name-only) name HR typed in."""
    return ((candidate.profile.full_name if candidate.profile else None)
            or candidate.name or "").strip()


def find_documents_record(token, candidate: Candidate, zoho_email: str) -> dict:
    """Where a push by `zoho_email` would write. The Documents Collection
    record with that email -> {"action": "update", "record_id", ...}; else
    the Pre_Induction_Procedure record with that Mail_ID -> {"action":
    "create", "pre_record_id", ...}; else {"action": "create_pre_induction"}:
    HR fills the Pre-Induction popup, the push creates that record first and
    then the linked Documents record.
    All carry "form", "pre_induction_id", "name", "email", "email_matches"."""
    email = (zoho_email or "").strip()
    if not email or "@" not in email or len(email) > 254:
        raise ZohoPushError("Enter the candidate email used on the Zoho record.")
    form, entry = documents_target(candidate)
    known = {e.lower() for e in _candidate_emails(candidate)}
    base = {"form": form, "email": email, "email_matches": email.lower() in known}

    hit = _one_by_email(token, form, email, entry["email_field"], "Documents Collection")
    if hit:
        row = _hit_row(hit)
        linked = str(row.get(entry["pre_induction_field"]) or "").strip()
        out = {**base, "action": "update", "record_id": _hit_id(hit),
               "pre_induction_id": linked,
               "name": str(row.get(entry["name_field"]) or "").strip()}
        if linked:
            return out
        # Not linked yet: the push links it to the Pre-Induction record
        # (found, or created first) in the same go.
        out["needs_link"] = True
        pre = _one_by_email(token, PRE_INDUCTION_FORM, email, PRE_INDUCTION_EMAIL_FIELD,
                            "Pre-Induction")
        if pre:
            prow = _hit_row(pre)
            out.update(pre_record_id=_hit_id(pre), pre_row=prow,
                       pre_induction_id=str(prow.get(PRE_INDUCTION_ID_FIELD) or "").strip())
        return out

    pre = _one_by_email(token, PRE_INDUCTION_FORM, email, PRE_INDUCTION_EMAIL_FIELD,
                        "Pre-Induction")
    if not pre:
        return {**base, "action": "create_pre_induction", "pre_induction_id": "",
                "name": _candidate_name(candidate)}
    row = _hit_row(pre)
    name = " ".join(str(row.get(k) or "").strip() for k in ("First_Name", "Last_Name")).strip()
    return {**base, "action": "create", "pre_record_id": _hit_id(pre), "pre_row": row,
            "pre_induction_id": str(row.get(PRE_INDUCTION_ID_FIELD) or "").strip(),
            "name": name}


# Zoho runs a workflow when a Pre_Induction_Procedure record is added (the
# Zoho team's Deluge: zoho.people.create("documents_collection_trainee", ...)):
# it creates the linked, empty Documents Collection record itself, as the
# Portalsupport account, about 2 s later (seen 2026-11-24). The push waits for
# that record and uploads into it rather than inserting a second one.
WORKFLOW_WAIT_SECONDS = 30
WORKFLOW_POLL_SECONDS = 3


def _wait_for_workflow_record(token, form: str, entry: dict, email: str,
                              pre_id: str) -> str | None:
    """Id of the Documents record Zoho's workflow made for `pre_id`, or None
    when none appears within WORKFLOW_WAIT_SECONDS."""
    import time
    deadline = time.monotonic() + WORKFLOW_WAIT_SECONDS
    while True:
        try:
            hits = _zc.find_by_email(token, form, email, entry["email_field"])
        except _zc.ZohoError:
            hits = []
        for hit in hits:
            row = _hit_row(hit)
            if not _is_draft(hit) and str(row.get(entry["pre_induction_field"] + ".ID")
                                          or "").strip() == str(pre_id):
                return _hit_id(hit)
        if time.monotonic() >= deadline:
            return None
        time.sleep(WORKFLOW_POLL_SECONDS)


def _file_signature(source) -> str:
    """Identifies one upload's content: the stored path for a file on disk
    (stored names are unique per upload), a hash for in-memory bytes."""
    if isinstance(source, (bytes, bytearray)):
        import hashlib
        return "sha256:" + hashlib.sha256(source).hexdigest()
    return "path:" + os.path.basename(str(source))


def push_documents(candidate: Candidate, *, actor, zoho_email: str | None = None,
                   pre_induction: dict | None = None) -> dict:
    """Upload the candidate's Document Collection files (and generated PDFs)
    into their Documents Collection form. With `zoho_email` (see
    find_documents_record): updates the record with that email, leaving the
    Zoho team's name / email alone; else creates one (not a draft), linked to
    the Pre-Induction record with that Mail_ID — created first from the
    popup's `pre_induction` values when there is none. Without zoho_email: the record
    already linked, else the one Zoho has for their email, else inserts one.
    Returns {"record_id", "form", "status", "created", "files", "skipped"};
    raises ZohoPushError."""
    form, entry = documents_target(candidate)
    email = candidate.email or ""
    if not email:
        raise ZohoPushError("Candidate has no email on record — Zoho's duplicate check needs one.")

    files, skipped, missing = documents_files(candidate, entry)
    if missing:
        raise ZohoPushError("Cannot push: these documents are missing from the "
                            f"server's uploads folder: {', '.join(missing)}.")
    if not files:
        raise ZohoPushError("Nothing to push: the candidate has no uploaded documents yet.")

    name = ((candidate.profile.full_name if candidate.profile else None)
            or candidate.name or "").strip()
    email_field = entry["email_field"]
    token = actor.token   # the pushing HR's own token (app/services/zoho_oauth.py)
    record_id = None
    pre_created = None
    pre_draft = False
    pre_filled, pre_fill_error = [], None
    pre_id = None
    old_unlinked = None
    fields = _form_fields(token, form)
    if zoho_email:
        target = find_documents_record(token, candidate, zoho_email)
        pre_field = entry["pre_induction_field"]
        if target["action"] != "update" or target.get("needs_link"):
            # One go: Pre-Induction record (existing, else created now) first,
            # then the Documents record linked to it.
            if pre_field not in fields:
                raise ZohoPushError(f"Your Zoho role cannot see the Pre-Induction ID field "
                                    f"({pre_field}) on '{form}'." + _PERMISSION_HELP)
            if target.get("pre_record_id"):
                pre_id = target["pre_record_id"]
                # Fill its blanks from the portal; never blocks the documents.
                try:
                    pre_filled = fill_pre_induction(token, candidate, pre_id,
                                                    target.get("pre_row") or {}, target["email"])
                except ZohoPushError as exc:
                    pre_fill_error = str(exc)
            else:
                pre_id, pre_draft = create_pre_induction(token, candidate, target["email"],
                                                         pre_induction)
                pre_created = pre_id
                workflow_id = _wait_for_workflow_record(token, form, entry,
                                                        target["email"], pre_id)
                if workflow_id:
                    # Upload into Zoho's own linked record, never leave it empty.
                    # An older unlinked record of ours stays for HR to delete.
                    if target["action"] == "update" and target["record_id"] != workflow_id:
                        old_unlinked = target["record_id"]
                    target = {**target, "action": "update", "record_id": workflow_id}
        if target["action"] == "update":
            # The Zoho team's record: its name / email stay as they entered them.
            record_id = target["record_id"]
            payload = {pre_field: pre_id} if pre_id else {}
        else:
            # New record tied to the Pre-Induction one, as the Zoho team's
            # Deluge sample does it.
            payload = {email_field: target["email"], entry["name_field"]: target["name"] or name,
                       pre_field: pre_id}
    else:
        payload = {email_field: email, entry["name_field"]: name}

    # A failure after this point leaves the new Pre-Induction record in Zoho;
    # the next push finds a complete one by email and links to it. A draft
    # it cannot see, so publishing again would add a second draft.
    pre_note = ("" if not pre_created else
                f" The Pre-Induction draft ({pre_created}) was created in Zoho; delete it there "
                "before publishing again, or the next attempt adds another draft." if pre_draft else
                f" The Pre-Induction record ({pre_created}) was created; publish again to "
                "link the documents to it.")
    hidden = _drop_hidden(fields, payload, files)
    pushed_by_status = _add_pushed_by(fields, payload, actor.employee_record_id)

    # A Trainee's Reference Check push writes the same record.
    if not zoho_email and not record_id and candidate.zoho_doc_form == form:
        record_id = candidate.zoho_doc_record_id
    if not zoho_email and not record_id and form == settings.ZOHO_REFERENCE_CHECK_WRITE_FORM:
        record_id = candidate.zoho_ref_record_id
    if not zoho_email and not record_id:
        try:
            existing = _zc.find_by_email(token, form, email, email_field)
        except _zc.ZohoUnreachable as exc:
            raise ZohoPushError(_network_message(exc)) from exc
        except _zc.ZohoError as exc:
            raise ZohoPushError(
                f"Duplicate check against Zoho failed, refusing to insert: {exc}") from exc
        if len(existing) > 1:
            raise ZohoPushError(
                f"{len(existing)} records for {email} already exist on '{form}'. "
                "Remove the duplicates in Zoho first, then publish again.")
        if existing:
            record_id = _hit_id(existing[0])
            if not record_id:
                raise ZohoPushError(f"Could not read the id of the existing Zoho record: "
                                    f"{str(existing[0])[:400]}")

    # Re-sync to the same record: leave out files Zoho already has. Uploaded
    # documents are matched by their stored file (a replacement gets a new
    # one); generated PDFs by their bytes.
    signatures = {f[0]: _file_signature(f[3]) for f in files}
    unchanged = 0
    if record_id and record_id == candidate.zoho_doc_record_id and candidate.zoho_doc_form == form:
        import json
        try:
            already = json.loads(candidate.zoho_doc_sent or "{}")
        except ValueError:
            already = {}
        before = len(files)
        files = [f for f in files if already.get(f[0]) != signatures[f[0]]]
        unchanged = before - len(files)
    sent = {f[0]: signatures[f[0]] for f in files}

    if record_id and not files and not payload:
        # Nothing new for Zoho: skip the round trip entirely.
        return {"record_id": record_id, "form": form, "status": "SYNCED", "created": False,
                "files": 0, "unchanged": unchanged, "sent": sent, "skipped": skipped,
                "pre_linked": False, "pushed_by": pushed_by_status, "hidden_fields": hidden}

    _zc.log("push.request", source="hr-portal", target="documents", form=form,
            candidate_id=candidate.id, email=email, record_id=record_id,
            files=[f[0] for f in files], unchanged=unchanged)
    try:
        response = (_zc.update_record(token, form, record_id, payload, files=files)
                    if record_id
                    else _zc.insert_record(token, form, payload, files=files))
    except _zc.ZohoUnreachable as exc:
        _zc.log("push.error", source="hr-portal", form=form, candidate_id=candidate.id,
                reason="unreachable", message=str(exc))
        raise ZohoPushError(_network_message(exc) + pre_note) from exc
    except _zc.ZohoError as exc:
        _zc.log("push.error", source="hr-portal", form=form, candidate_id=candidate.id,
                message=str(exc))
        raise ZohoPushError(f"Zoho rejected the push: {exc}{pre_note}") from exc

    _zc.log("push.response", source="hr-portal", form=form, candidate_id=candidate.id,
            response=response)
    # Zoho can return a Pre-Induction record by email (a draft, say) that the
    # lookup then refuses (7016 "Invalid value ... for the field
    # 'pre_induction_id1'"). The documents still go in: retry unlinked.
    pre_field = entry["pre_induction_field"]
    link_refused = None
    if (pre_field in payload and _zc.has_errors(response)
            and "7016" in str(response) and pre_field in str(response)):
        link_refused = payload.pop(pre_field)
        _zc.log("push.request", source="hr-portal", target="documents", form=form,
                candidate_id=candidate.id, email=email, retry="without_pre_induction_link",
                refused=link_refused, files=[f[0] for f in files])
        try:
            response = (_zc.update_record(token, form, record_id, payload, files=files)
                        if record_id else _zc.insert_record(token, form, payload, files=files))
        except _zc.ZohoUnreachable as exc:
            raise ZohoPushError(_network_message(exc) + pre_note) from exc
        except _zc.ZohoError as exc:
            raise ZohoPushError(f"Zoho rejected the push: {exc}{pre_note}") from exc
        _zc.log("push.response", source="hr-portal", form=form, candidate_id=candidate.id,
                response=response)
    if _zc.has_errors(response):
        raise ZohoPushError(_error_message(response, form, record_id) + pre_note)

    new_id = record_id or _zc.record_id_from(response)
    if not new_id:
        raise ZohoPushError(f"Zoho did not return a record id: {str(response)[:600]}")
    return {"record_id": new_id, "form": form, "status": "SYNCED", "created": not record_id,
            "files": len(files), "unchanged": unchanged, "sent": sent, "skipped": skipped,
            "pre_linked": bool(pre_id) and not link_refused, "pre_record_id": pre_id,
            "pre_created": pre_created, "pre_draft": pre_draft, "link_refused": link_refused,
            "pre_filled": pre_filled, "pre_fill_error": pre_fill_error,
            "old_unlinked": old_unlinked,
            "pushed_by": pushed_by_status, "hidden_fields": hidden}


# "New Joiner Documents Track" (form API name Referral_Bonus). Each document
# has a status picklist and a submission date. Its upload fields are left
# empty: the files go to the Documents Collection form. Written by the
# "Publish Documents" push, right after the Documents Collection record,
# from the Document Collection form's "Do you have it now?" answers.
# Employee Name (Referrer_Name) is a lookup into P_Employee: it takes the
# employee's record id, never a name (a name fails with 7016).
DECL_NAME_FIELD = "Referrer_Name"
EMPLOYEE_FORM = "P_Employee"
EMPLOYEE_EMAIL_FIELDS = ("EmailID", "Other_Email")    # official, personal
DECL_COMMENT_FIELD = "comments"     # names the candidate while Employee Name is empty
# Declaration key prefix -> (status field, date field)
DECL_DOCS = {
    "semester_marksheets": ("individual_semester_mark_stateme",
                            "individual_semester_mark_statement_submission_date"),
    "consolidated_provisional": ("consolidated_mark_statement_and_provisional_certificate",
                                 "consolidated_mark_provisional_certificate_submission_date"),
    "degree_certificate": ("degree_certific", "degree_certificate_submission_date"),
    "pan_card": ("pan_card", "pan_card_submission_date"),
    "relieving_experience": ("relieving_letter", "relieving_letter_submission_date"),
}


def _zoho_date(value) -> str:
    """DD/MM/YYYY (the portal's format) -> Zoho's dd-MMM-yyyy; blank stays blank."""
    from datetime import datetime
    text = str(value or "").strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).strftime("%d-%b-%Y")
        except ValueError:
            continue
    return text


def _is_pending(candidate: Candidate, key: str) -> bool:
    d = candidate.declaration_details
    pending = d is not None and (getattr(d, f"{key}_pending") or "") == "Yes"
    exp = candidate.exp_declaration_details   # retired form, older candidates only
    if key == "relieving_experience" and exp is not None:
        pending = pending or exp.relieving_experience_pending == "Yes"
    return pending


def declaration_pending(candidate: Candidate) -> bool:
    """True when the candidate said they will submit at least one document later."""
    return any(_is_pending(candidate, key) for key in DECL_DOCS)


def declaration_due(candidate: Candidate) -> bool:
    """Whether Publish Documents should also write the Declaration: something
    is pending, or a record exists already (so a now-uploaded document turns
    from Required to Submitted)."""
    return declaration_pending(candidate) or bool(candidate.zoho_decl_record_id)


def declaration_payload(candidate: Candidate) -> dict:
    """Zoho inputData for the Declaration. A pending document is "Required"
    with its expected date. One the candidate has (answered Yes on Document
    Collection) is "Submitted" with the date they submitted it, so a re-push
    after a late upload closes it. A document never asked (relieving letter
    for a fresher) is not sent, so Zoho shows "-Select-"."""
    d = candidate.declaration_details
    payload = {}
    for key, (status_f, date_f) in DECL_DOCS.items():
        if _is_pending(candidate, key):
            payload[status_f] = "Required"
            date = _zoho_date(getattr(d, f"{key}_expected_date"))
        elif d is not None and getattr(d, f"{key}_pending") == "No":
            payload[status_f] = "Submitted"
            date = _zoho_date(d.declaration_date)
        else:
            continue
        if date:
            payload[date_f] = date
    return payload


def _hit_id(hit) -> str:
    """getRecords keys each hit by its record id: {"<id>": [{fields}]}."""
    return next((str(k) for k in (hit if isinstance(hit, dict) else {}) if str(k).isdigit()), "")


def _candidate_emails(candidate: Candidate) -> list[str]:
    """Every email the candidate is known by, official one first."""
    cif = candidate.cif_details
    emails = [cif.hr_candidate_email if cif else None, candidate.email,
              candidate.profile.email if candidate.profile else None]
    return list(dict.fromkeys(e.strip() for e in emails if e and e.strip()))


def _employee_record_id(token, candidate: Candidate) -> str:
    """The candidate's Zoho employee record id, found by email, or "" when
    they are not a Zoho employee yet. A lookup failure aborts the push."""
    emails = _candidate_emails(candidate)
    if not emails:
        raise ZohoPushError("Candidate has no email on record to find their Zoho employee by.")
    for email in emails:
        for field in EMPLOYEE_EMAIL_FIELDS:
            try:
                hits = _zc.find_by_email(token, EMPLOYEE_FORM, email, field)
            except _zc.ZohoUnreachable as exc:
                raise ZohoPushError(_network_message(exc)) from exc
            except _zc.ZohoError as exc:
                raise ZohoPushError(f"Could not look up the Zoho employee: {exc}") from exc
            if len(hits) > 1:
                raise ZohoPushError(f"{len(hits)} Zoho employees have the email {email}; "
                                    "fix the duplicates in Zoho, then publish again.")
            if hits and _hit_id(hits[0]):
                return _hit_id(hits[0])
    return ""


def push_declaration(candidate: Candidate, *, actor) -> dict:
    """Write the Declaration into ZOHO_DECLARATION_WRITE_FORM: one status /
    expected date per document, no uploads. The first push inserts; later pushes update the linked record.
    Returns {"record_id", "status", "created"}; raises ZohoPushError."""
    form = settings.ZOHO_DECLARATION_WRITE_FORM
    if not form:
        raise ZohoPushError("Zoho push is not configured: set "
                            "ZOHO_DECLARATION_WRITE_FORM in .env.")
    if not declaration_due(candidate):
        raise ZohoPushError("No pending documents declared on the Document Collection form.")

    payload = declaration_payload(candidate)

    token = actor.token   # the pushing HR's own token (app/services/zoho_oauth.py)

    # New joiners are often not Zoho employees yet. Employee Name is optional
    # on the form, so the record is written without it and named in Comments;
    # a re-sync once the employee exists fills Employee Name in.
    employee_id = _employee_record_id(token, candidate)
    if employee_id:
        payload[DECL_NAME_FIELD] = employee_id
    else:
        emails = _candidate_emails(candidate)
        payload[DECL_COMMENT_FIELD] = (
            f"Candidate: {candidate.name or ''}{f' ({emails[0]})' if emails else ''}. "
            "Not yet a Zoho employee; Employee Name is set on re-sync once they are.")
    fields = _form_fields(token, form)
    hidden = _drop_hidden(fields, payload)
    pushed_by_status = _add_pushed_by(fields, payload, actor.employee_record_id)

    # A tracker record already on this employee is theirs, so it is updated
    # rather than duplicated; more than one needs sorting out in Zoho first.
    record_id = candidate.zoho_decl_record_id
    if not record_id and employee_id:
        try:
            existing = _zc.find_by_email(token, form, employee_id, DECL_NAME_FIELD)
        except _zc.ZohoUnreachable as exc:
            raise ZohoPushError(_network_message(exc)) from exc
        except _zc.ZohoError as exc:
            raise ZohoPushError(
                f"Duplicate check against Zoho failed, refusing to insert: {exc}") from exc
        if len(existing) > 1:
            raise ZohoPushError(
                f"{len(existing)} records for this employee already exist on '{form}'. "
                "Remove the duplicates in Zoho first, then publish again.")
        if existing:
            record_id = _hit_id(existing[0])
            if not record_id:
                raise ZohoPushError(f"Could not read the id of the existing Zoho record: "
                                    f"{str(existing[0])[:400]}")

    _zc.log("push.request", source="hr-portal", target="declaration", form=form,
            candidate_id=candidate.id, record_id=record_id, fields=len(payload))
    try:
        response = (_zc.update_record(token, form, record_id, payload)
                    if record_id
                    else _zc.insert_record(token, form, payload))
    except _zc.ZohoUnreachable as exc:
        _zc.log("push.error", source="hr-portal", form=form, candidate_id=candidate.id,
                reason="unreachable", message=str(exc))
        raise ZohoPushError(_network_message(exc)) from exc
    except _zc.ZohoError as exc:
        _zc.log("push.error", source="hr-portal", form=form, candidate_id=candidate.id,
                message=str(exc))
        raise ZohoPushError(f"Zoho rejected the push: {exc}") from exc

    _zc.log("push.response", source="hr-portal", form=form, candidate_id=candidate.id,
            response=response)
    if _zc.has_errors(response):
        raise ZohoPushError(_error_message(response, form, record_id))

    new_id = record_id or _zc.record_id_from(response)
    if not new_id:
        raise ZohoPushError(f"Zoho did not return a record id: {str(response)[:600]}")
    return {"record_id": new_id, "form": form, "status": "SYNCED", "created": not record_id,
            "employee_linked": bool(employee_id), "pushed_by": pushed_by_status,
            "hidden_fields": hidden}


# "Consultant Tracker" (form API name consultant_tracker). The On-Demand form
# answers only a few of its fields; the rest (department, manager, agreement,
# SOW/NDA/MSA...) are mandatory there, so the record is written with
# skipMandatoryFields (a normal record, not a draft) for HR to complete in
# Zoho. Matched on Consultant_Email.
OD_EMAIL_FIELD = "Consultant_Email"
OD_CONSULTANT_TYPE = "On - Demand Consultant"
# Portal consultant sub-type -> Zoho Consultant_Type picklist value, spelled
# exactly as Zoho lists them (consultant_tracker and Pre_Induction_Procedure's
# consultant_type, read 2026-11-25).
OD_CONSULTANT_TYPES = {
    "ONDEMAND": OD_CONSULTANT_TYPE,
    "FULLTIME": "Full time Consultant",
    "C2C_FULLTIME": "Corp to Corp (Full time)",
    "C2C_ONDEMAND": "Corp to Corp (On-Demand)",
}
# These get a Pre-Induction record first (its own button), and their
# Consultant Tracker record carries its Pre-Induction ID.
OD_PRE_INDUCTION_TYPES = {"FULLTIME", "C2C_FULLTIME"}
OD_PRE_INDUCTION_LINK_FIELD = "pre_induction_id"   # Text on consultant_tracker
OD_CONSULTANT_NAME_FIELD = "Consultant_Name"       # lookup into P_Employee
PRE_CREATE_CONSULTANT_FIELD = "create_consultant_record"   # Checkbox on Pre-Induction
# On-Demand types: RM / FH / HR / COO status picklists start at this value.
OD_PENDING = "Pending"
OD_PENDING_FIELDS = ("RM_Status", "Agreement_Status", "Head_HR_status", "COO_Status")
OD_COMMENT_FIELD = "Comments_Notes"      # answers the form has no field for
# On-Demand document key -> Zoho upload field
OD_FILES = {"aadhar_card": "Aadhar_Card", "pan_card": "Pan_Card",
            "passport_size_photo": "Passport_Size_Photo", "resume": "Resume",
            "sow": "SOW", "nda": "NDA", "msa": "MSA", "approval_mail": "Approval_Email"}
# The generated On-Demand form PDF (answers + every upload, including the
# candidate's own "Other Documents" file) goes here. Interview Feedbacks and
# Approval Email have no source in the portal; HR adds them in Zoho.
OD_PDF_FIELD = "Other_Documents"

# SOW (app/services/sow_extract.py) -> Consultant Tracker, API names from
# the Zoho team's field sheet (2026-12-15). A field Zoho already holds a
# value for (filled by hand) is never overwritten; Zoho itself refuses to
# change agreement_end_date_initial once set (7353).
SOW_START_FIELD = "Agreement_Start_Date"
SOW_END_FIELD = "agreement_end_date_initial"
SOW_NOTICE_FIELD = "Notice_Days"
SOW_COST_FIELD = "Consultant_Cost"
SOW_SCOPE_FIELDS = ("Scope_of_work", "scope_of_work_2", "scope_of_work_3")
SOW_TIMINGS_FIELD = "Work_timings"        # Work timings <- SOW "Project Schedule"
# Not on the sheet: used only when the form has them, found by name/label.
SOW_MANAGER_FIELD = "Reporting_Manager"
_COMPONENTS_CACHE: dict = {}   # (token, form) -> (fetched_at, {labelname: component})


def _form_components(token, form: str) -> dict:
    """{labelname: component dict} of any form, as the token's account sees
    it; {} when Zoho will not say. Cached like _form_fields."""
    import time
    hit = _COMPONENTS_CACHE.get((token, form))
    if hit and time.monotonic() - hit[0] < _FIELDS_TTL_SECONDS:
        return hit[1]
    try:
        raw = _zc.api("GET", f"forms/{form}/components", token=token)
    except _zc.ZohoError:
        return {}
    comps = {}

    def walk(node):
        if isinstance(node, dict):
            if node.get("labelname"):
                comps[node["labelname"]] = node
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(raw)
    _COMPONENTS_CACHE[(token, form)] = (time.monotonic(), comps)
    return comps


def _comp_title(comp: dict) -> str:
    """A component's display label, lower-case ("" when Zoho gives none)."""
    for key in ("displayname", "displayName", "DisplayName", "label", "Label"):
        if comp.get(key):
            return str(comp[key]).lower()
    return ""


def _find_component(comps: dict, api_name: str, *words: str) -> str:
    """API name of the component called `api_name`, else of the one whose
    API name or label contains every word in `words`; "" when none / several."""
    if api_name and api_name in comps:
        return api_name
    if not words:
        return ""
    hits = [name for name, comp in comps.items()
            if all(w in f"{name.lower()} {_comp_title(comp)}" for w in words)]
    return hits[0] if len(hits) == 1 else ""


def _name_tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z]+", str(text or "").lower()) if len(t) > 1}


def _manager_value(comp: dict, name: str) -> str:
    """What to write for the SOW's reporting manager: the employee record id
    of a lookup (the one option whose label holds every word of the name),
    the name itself for a text field, "" when no single match."""
    if comp.get("comptype") not in ("Lookup", "lookup", "Employee"):
        return name if comp.get("comptype") in ("Text", "Textarea", "SingleLine", None) else ""
    want = _name_tokens(name)
    if not want:
        return ""
    hits = [o["id"] for o in _component_options(comp) if want <= _name_tokens(o["label"])]
    return hits[0] if len(hits) == 1 else ""


def _text_or_option(comp: dict | None, text: str) -> str:
    """`text` for a free-text field; for a picklist the option whose label
    matches it ignoring case, spaces and punctuation, else ""."""
    if not comp or comp.get("comptype") not in ("Picklist", "picklist", "Dropdown", "Radio"):
        return text
    def norm(s):
        return re.sub(r"[^a-z0-9]", "", str(s or "").lower())
    want = norm(text)
    return next((o["id"] for o in _component_options(comp) if norm(o["label"]) == want), "")


def _filled(value) -> bool:
    """True when Zoho already holds a real value (lookups come as dicts/ids)."""
    if isinstance(value, (dict, list)):
        return bool(value)
    return str(value or "").strip() not in ("", "0", "0.0", "0.00", "-", "null")


def merge_sow(payload: dict, sow_values: dict, current: dict | None, info: dict) -> None:
    """Add each SOW value to `payload` only when the Zoho record (`current`)
    has nothing in that field; a filled field is listed in info["kept"].
    `current` None (record unreadable) writes none of them."""
    if sow_values and current is None:
        info["notes"].append("The Zoho record could not be read, so the SOW fields were "
                             "left alone (they may already be filled by hand).")
        return
    for key, value in sow_values.items():
        if _filled(current.get(key)):
            info["kept"].append(key)
        else:
            payload[key] = value
            info["written"].append(key)


def _sow_values(candidate: Candidate, token, form: str, fields: set[str]) -> tuple[dict, dict]:
    """({Zoho field: value}, info) read from the candidate's latest SOW
    upload. Never raises: a SOW that cannot be read only adds a note."""
    from app.models import FormType
    from app.services import sow_extract
    from app.utils.file_storage import upload_path
    info = {"found": [], "written": [], "kept": [], "notes": []}
    docs = [d for d in candidate.documents
            if d.form_type == FormType.ONDEMAND and d.field_key == "sow"]
    if not docs:
        info["notes"].append("No SOW uploaded, so the agreement fields were not filled.")
        return {}, info
    doc = max(docs, key=lambda d: d.id or 0)
    try:
        with open(upload_path(doc.stored_filename), "rb") as fh:
            data = fh.read()
        terms = sow_extract.extract(data, doc.content_type, doc.original_filename)
    except Exception as exc:   # noqa: BLE001 - the SOW must not sink the push
        _zc.log("push.error", source="hr-portal", target="sow", candidate_id=candidate.id,
                message=f"reading SOW: {type(exc).__name__}: {exc}")
        info["notes"].append("The SOW could not be read, so the agreement fields were not filled.")
        return {}, info
    info["found"] = terms.found()

    values = {}
    if terms.start_date:
        values[SOW_START_FIELD] = terms.start_date.strftime("%d-%b-%Y")
    if terms.end_date:
        values[SOW_END_FIELD] = terms.end_date.strftime("%d-%b-%Y")
    if terms.notice_days is not None:
        values[SOW_NOTICE_FIELD] = str(terms.notice_days)
    if terms.cost:
        values[SOW_COST_FIELD] = terms.cost
        if terms.cost_unit:
            info["cost_unit"] = terms.cost_unit
    for name, text in zip(SOW_SCOPE_FIELDS, sow_extract.pack_scopes(terms.scopes)):
        values[name] = text

    comps = _form_components(token, form)
    if terms.end_date:
        actual = _find_component(comps, "", "actual", "end")
        if actual and actual != SOW_END_FIELD:
            values[actual] = terms.end_date.strftime("%d-%b-%Y")
    if terms.reporting_manager:
        mgr = _find_component(comps, SOW_MANAGER_FIELD, "reporting", "manager")
        value = _manager_value(comps[mgr], terms.reporting_manager) if mgr else ""
        if value:
            values[mgr] = value
        else:
            info["notes"].append(f"Reporting Manager \"{terms.reporting_manager}\" (from the SOW) "
                                 "could not be matched to a Zoho field or employee; set it in Zoho.")
    if terms.schedule:
        value = _text_or_option(comps.get(SOW_TIMINGS_FIELD), terms.schedule)
        if value:
            values[SOW_TIMINGS_FIELD] = value
        else:
            info["notes"].append(f"Project Schedule \"{terms.schedule}\" (from the SOW) is not "
                                 "one of Zoho's Work timings options; set it in Zoho.")
    values = {k: v for k, v in values.items() if k in fields}
    _zc.log("push.request", source="hr-portal", target="sow", candidate_id=candidate.id,
            found=info["found"], fields=sorted(values))
    return values, info


def ondemand_payload(candidate: Candidate) -> dict:
    """Zoho inputData for the Consultant form."""
    od = candidate.ondemand_details
    first, _, last = (od.full_name or candidate.name or "").strip().partition(" ")
    payload = {
        "First_Name": first,
        "Last_Name": last.strip() or first,     # mandatory; single names repeat
        OD_EMAIL_FIELD: od.email or "",
        "Personal_Email_ID": od.email or "",
        "Contact_Number": "".join(ch for ch in od.contact_number or "" if ch.isdigit()),
        "Consultant_Type": OD_CONSULTANT_TYPES.get(candidate.consultant_type or "ONDEMAND",
                                                   OD_CONSULTANT_TYPE),
        "Name_as_in_the_Bank_account": od.bank_account_name or "",
        "Account_Number": od.bank_account_number or "",
        "Bank_Name": od.bank_name or "",
        "IFSC_Code": od.bank_ifsc_code or "",
    }
    account_type = (od.bank_account_type or "").strip().lower()
    if account_type.startswith("sav"):
        payload["Account_Type"] = "Savings"
    elif account_type.startswith("cur"):
        payload["Account_Type"] = "Current"
    notes = [f"{label}: {value}" for label, value in (
        ("Alternate Email", od.alternate_email), ("Alternate Contact Number", od.alternate_number),
        ("LinkedIn", od.linkedin_link), ("Date of Birth", od.date_of_birth),
        ("Blood Group", od.blood_group), ("Bank Branch", od.bank_branch)) if value]
    if notes:
        payload[OD_COMMENT_FIELD] = "\n".join(notes)
    if settings.ZOHO_CONSULTANT_NAME_DEFAULT:
        payload[OD_CONSULTANT_NAME_FIELD] = settings.ZOHO_CONSULTANT_NAME_DEFAULT
    return {k: v for k, v in payload.items() if v}


def _consultant_type(candidate: Candidate) -> str:
    return candidate.consultant_type or "ONDEMAND"


def needs_pre_induction(candidate: Candidate) -> bool:
    """Full Time / Corp to Corp (Full Time) consultants."""
    return _consultant_type(candidate) in OD_PRE_INDUCTION_TYPES


def create_consultant_pre_induction(candidate: Candidate, *, actor) -> dict:
    """The first of a Full Time consultant's two buttons: the
    Pre_Induction_Procedure record for their email, created with
    skipMandatoryFields (a normal record, not a draft). When Zoho already has
    one for the email it is reused, never duplicated.
    Returns {"record_id", "pre_induction_id", "created", "form"}; raises
    ZohoPushError."""
    if not needs_pre_induction(candidate):
        raise ZohoPushError("Only Full Time and Corp to Corp (Full Time) consultants get a "
                            "Pre-Induction record.")
    od = candidate.ondemand_details
    if od is None:
        raise ZohoPushError("The candidate has not submitted the Consultant form yet.")
    email = (od.email or candidate.email or "").strip()
    if not email:
        raise ZohoPushError("Candidate has no email on record — Zoho's duplicate check needs one.")
    token = actor.token

    existing = _one_by_email(token, PRE_INDUCTION_FORM, email, PRE_INDUCTION_EMAIL_FIELD,
                             "Pre-Induction")
    if existing:
        return {"record_id": _hit_id(existing), "form": PRE_INDUCTION_FORM, "created": False,
                "pre_induction_id": str(_hit_row(existing).get(PRE_INDUCTION_ID_FIELD)
                                        or "").strip()}

    comps = _pre_induction_components(token)
    first, _, last = (od.full_name or candidate.name or "").strip().partition(" ")
    if not first:
        raise ZohoPushError("The candidate has no name on record for the Pre-Induction form.")
    values = {k: v for k, v in _pre_induction_defaults().items()
              if k in PRE_INDUCTION_HR_FIELDS and v}
    if not values.get("Reporting_Manager"):
        raise ZohoPushError("Zoho needs a Reporting Manager to create the Pre-Induction record: "
                            "set \"Reporting_Manager\" (a Zoho employee record id) in "
                            "ZOHO_PRE_INDUCTION_DEFAULTS in .env.")
    values.pop("Category", None)   # Fresher / Experienced: employees only
    payload = {"First_Name": first, "Last_Name": last.strip() or first,
               PRE_INDUCTION_EMAIL_FIELD: email, **values,
               "Employment_Type": "Consultant",
               "consultant_type": OD_CONSULTANT_TYPES[_consultant_type(candidate)],
               # Ticked, Zoho's workflow creates the linked Consultant Tracker
               # record (pre_induction_id = this PRECND... id) itself.
               PRE_CREATE_CONSULTANT_FIELD: "true"}
    phone = "".join(ch for ch in od.contact_number or "" if ch.isdigit())
    if phone:
        payload["Personal_Number"] = phone
    if od.blood_group and "Blood_Group" in comps:
        match = _match_option(od.blood_group, _component_options(comps["Blood_Group"]))
        if match:
            payload["Blood_Group"] = match
    # A picklist value Zoho does not list must not sink the push.
    for name in list(payload):
        comp = comps.get(name) or {}
        if (comp.get("comptype") in ("Picklist", "BloodGroup")
                and payload[name] not in {o["id"] for o in _component_options(comp)}):
            del payload[name]
    photo = _pre_induction_photo(candidate)
    files = [photo] if photo else []
    hidden = _drop_hidden(set(comps), payload, files)

    record_id = _insert_pre_induction(token, candidate, email, payload, files)
    return {"record_id": record_id, "pre_induction_id": _pre_induction_id(token, record_id, email),
            "created": True, "form": PRE_INDUCTION_FORM, "hidden_fields": hidden}


def _record_fields(token, form: str, record_id: str) -> dict:
    """One record's fields, flattened: getRecordByID nests them in a
    section list ({"<Form> Details": [{...}], "ApprovalStatus": ...})."""
    out = {}
    for key, value in _zc.get_record(token, form, record_id).items():
        if isinstance(value, list):
            for section in value:
                if isinstance(section, dict):
                    out.update(section)
        elif isinstance(value, dict):
            out.update(value)
        else:
            out[key] = value
    return out


def _pre_induction_id(token, record_id: str, email: str = "") -> str:
    """The PRECND... Pre-Induction ID of a Pre_Induction_Procedure record, or
    "". Read by record id; when that gives nothing (the account may lack
    getRecordByID access), from the email search, matched on record id."""
    try:
        found = str(_record_fields(token, PRE_INDUCTION_FORM, record_id)
                    .get(PRE_INDUCTION_ID_FIELD) or "").strip()
        if found:
            return found
        _zc.log("push.error", source="hr-portal", form=PRE_INDUCTION_FORM, record_id=record_id,
                message="getRecordByID returned no Pre_Induction_ID")
    except Exception as exc:   # noqa: BLE001 - fall through to the email search
        _zc.log("push.error", source="hr-portal", form=PRE_INDUCTION_FORM, record_id=record_id,
                message=f"getRecordByID failed: {exc}")
    if not email:
        return ""
    try:
        hits = _zc.find_by_email(token, PRE_INDUCTION_FORM, email, PRE_INDUCTION_EMAIL_FIELD)
    except _zc.ZohoError as exc:
        _zc.log("push.error", source="hr-portal", form=PRE_INDUCTION_FORM, record_id=record_id,
                message=f"email search failed: {exc}")
        return ""
    for hit in hits:
        if str(_hit_id(hit)) == str(record_id):
            return str(_hit_row(hit).get(PRE_INDUCTION_ID_FIELD) or "").strip()
    return ""


def _workflow_consultant_record(token, form: str, email: str, wait: bool) -> str | None:
    """Id of the Consultant Tracker record whose Consultant_Email is the
    Pre-Induction record's Mail_ID (Zoho's workflow copies it across),
    polling up to WORKFLOW_WAIT_SECONDS when `wait`. Drafts are ignored;
    several records raise ZohoPushError."""
    import time
    deadline = time.monotonic() + (WORKFLOW_WAIT_SECONDS if wait else 0)
    while True:
        hit = _one_by_email(token, form, email, OD_EMAIL_FIELD, "Consultant Tracker")
        if hit:
            return _hit_id(hit)
        if time.monotonic() >= deadline:
            return None
        time.sleep(WORKFLOW_POLL_SECONDS)


def _consultant_record_for_pre(token, form: str, candidate: Candidate,
                               email: str) -> tuple[str, str | None]:
    """(Pre-Induction ID or "", Consultant Tracker record id or None) for a
    Full Time consultant, matched on mail id: the Pre-Induction record was
    created with Mail_ID = `email`. When Zoho's workflow has not made the
    record yet, ticks Create Consultant Record on the Pre-Induction record
    (missing on records made before 2026-11-25) and waits for it. The
    Pre-Induction ID is optional: some Zoho roles cannot see it."""
    pre_rec = candidate.zoho_od_pre_record_id
    pre_id = candidate.zoho_od_pre_induction_id or _pre_induction_id(token, pre_rec, email)
    found = _workflow_consultant_record(token, form, email, wait=False)
    if found:
        return pre_id, found
    _zc.log("push.request", source="hr-portal", target="pre_induction_flag",
            form=PRE_INDUCTION_FORM, candidate_id=candidate.id, record_id=pre_rec)
    try:
        response = _zc.update_record(token, PRE_INDUCTION_FORM, pre_rec,
                                     {PRE_CREATE_CONSULTANT_FIELD: "true"}, skip_mandatory=True)
    except _zc.ZohoUnreachable as exc:
        raise ZohoPushError(_network_message(exc)) from exc
    except _zc.ZohoError as exc:
        _zc.log("push.error", source="hr-portal", form=PRE_INDUCTION_FORM,
                candidate_id=candidate.id, message=f"tick create_consultant_record: {exc}")
        return pre_id, None   # cannot trigger the workflow: insert a linked record
    _zc.log("push.response", source="hr-portal", form=PRE_INDUCTION_FORM,
            candidate_id=candidate.id, response=response)
    if _zc.has_errors(response):
        return pre_id, None
    return pre_id, _workflow_consultant_record(token, form, email, wait=True)


def push_ondemand(candidate: Candidate, *, actor) -> dict:
    """Write the Consultant form, with its uploads and the form PDF, into
    ZOHO_ONDEMAND_WRITE_FORM as a normal record (skipMandatoryFields, never a
    draft). Full Time types need their Pre-Induction record first
    (create_consultant_pre_induction) and are linked to it. Updates the record
    already linked to this candidate, else the one Zoho has for their email,
    else inserts one. Returns {"record_id", "status", "created"}; raises
    ZohoPushError."""
    form = settings.ZOHO_ONDEMAND_WRITE_FORM
    if not form:
        raise ZohoPushError("Zoho push is not configured: set "
                            "ZOHO_ONDEMAND_WRITE_FORM in .env.")
    from app.models import FormType
    from app.services import ondemand_pdf
    from app.utils.file_storage import upload_path
    reason = ondemand_pdf.not_ready_reason(candidate)
    if reason:
        raise ZohoPushError(reason)
    payload = ondemand_payload(candidate)
    email = payload.get(OD_EMAIL_FIELD) or candidate.email or ""
    if not email:
        raise ZohoPushError("Candidate has no email on record — Zoho's duplicate check needs one.")
    payload[OD_EMAIL_FIELD] = email
    two_step = needs_pre_induction(candidate)
    if two_step and not candidate.zoho_od_pre_record_id:
        raise ZohoPushError("Create the Pre-Induction record first, then upload the documents.")

    latest = {}
    for doc in sorted(candidate.documents, key=lambda d: d.id or 0):
        if doc.form_type == FormType.ONDEMAND and doc.field_key in OD_FILES:
            latest[doc.field_key] = doc
    files, missing = [], []
    for key, doc in latest.items():
        path = upload_path(doc.stored_filename)
        if not os.path.exists(path):
            missing.append(key)
            continue
        files.append((OD_FILES[key], doc.original_filename,
                      doc.content_type or "application/octet-stream", path))
    if missing:
        raise ZohoPushError("Cannot push: these documents are missing from the "
                            f"server's uploads folder: {', '.join(missing)}.")
    name = (candidate.ondemand_details.full_name or candidate.name or "").strip()
    safe = "".join(ch if ch.isalnum() else "_" for ch in (name or "candidate")).strip("_")
    files.append((OD_PDF_FIELD, f"OnDemand_Form_{safe or candidate.id}.pdf", "application/pdf",
                  ondemand_pdf.build(candidate)))

    token = actor.token   # the pushing HR's own token (app/services/zoho_oauth.py)

    fields = _form_fields(token, form)
    hidden = _drop_hidden(fields, payload, files)
    pushed_by_status = _add_pushed_by(fields, payload, actor.employee_record_id)

    # Earlier pushes saved drafts. A draft is not carried forward: a real
    # record is created and HR deletes the old draft in Zoho.
    record_id = candidate.zoho_od_record_id
    old_draft = None
    if record_id and candidate.zoho_od_status == "DRAFT":
        old_draft, record_id = record_id, None
    pre_id = None
    if two_step:
        # Into the Consultant Tracker record Zoho's workflow made for the
        # Pre-Induction record; inserted (linked) only if it never appears.
        pre_id, record_id = _consultant_record_for_pre(token, form, candidate, email)
        if pre_id and OD_PRE_INDUCTION_LINK_FIELD in fields:
            payload[OD_PRE_INDUCTION_LINK_FIELD] = pre_id
    elif not record_id:
        # The record Zoho already has for the email (made by hand, or by a
        # Zoho workflow from the Pre-Induction record), drafts excluded.
        hit = _one_by_email(token, form, email, OD_EMAIL_FIELD, "Consultant Tracker")
        record_id = _hit_id(hit) if hit else None
    # What Zoho already holds, so nothing filled by hand is overwritten;
    # None = could not be read (then those fields are left alone).
    current = {}
    if record_id:
        try:
            current = _record_fields(token, form, record_id)
        except _zc.ZohoError:
            current = None

    # SOW terms: only into fields that are still empty in Zoho.
    sow_values, sow_info = _sow_values(candidate, token, form, fields)
    merge_sow(payload, sow_values, current, sow_info)

    if not two_step:
        # On-Demand types: approval statuses start Pending (only where Zoho
        # has none, so a re-sync never undoes an approval), and Pre-Induction
        # ID (Admin Use) carries the record's own Zoho id.
        if current is None:
            current = {k: "?" for k in OD_PENDING_FIELDS}   # unknown: leave them alone
        if record_id:
            payload[OD_PRE_INDUCTION_LINK_FIELD] = record_id
        for key in OD_PENDING_FIELDS:
            if key in fields and not str(current.get(key) or "").strip():
                payload[key] = OD_PENDING
        if OD_PRE_INDUCTION_LINK_FIELD not in fields:
            payload.pop(OD_PRE_INDUCTION_LINK_FIELD, None)

    _zc.log("push.request", source="hr-portal", target="ondemand", form=form,
            candidate_id=candidate.id, email=email, record_id=record_id, fields=len(payload),
            files=[f[0] for f in files])
    try:
        response = (_zc.update_record(token, form, record_id, payload, files=files,
                                      skip_mandatory=True)
                    if record_id
                    else _zc.insert_record(token, form, payload, files=files,
                                           skip_mandatory=True))
    except _zc.ZohoUnreachable as exc:
        _zc.log("push.error", source="hr-portal", form=form, candidate_id=candidate.id,
                reason="unreachable", message=str(exc))
        raise ZohoPushError(_network_message(exc)) from exc
    except _zc.ZohoError as exc:
        _zc.log("push.error", source="hr-portal", form=form, candidate_id=candidate.id,
                message=str(exc))
        raise ZohoPushError(f"Zoho rejected the push: {exc}") from exc

    _zc.log("push.response", source="hr-portal", form=form, candidate_id=candidate.id,
            response=response)
    if _zc.has_errors(response):
        raise ZohoPushError(_error_message(
            response, form, record_id,
            "Zoho reported an error — it usually names the offending field"))

    new_id = record_id or _zc.record_id_from(response)
    if not new_id:
        raise ZohoPushError(f"Zoho did not return a record id: {str(response)[:600]}")
    if not two_step and not record_id and OD_PRE_INDUCTION_LINK_FIELD in fields:
        # The new record's id is only known now: write it into Pre-Induction
        # ID (Admin Use). Failure here does not undo the created record.
        try:
            follow = _zc.update_record(token, form, new_id, {OD_PRE_INDUCTION_LINK_FIELD: new_id},
                                       skip_mandatory=True)
            _zc.log("push.response", source="hr-portal", form=form, candidate_id=candidate.id,
                    target="ondemand_record_id", response=follow)
        except _zc.ZohoError as exc:
            _zc.log("push.error", source="hr-portal", form=form, candidate_id=candidate.id,
                    message=f"writing pre_induction_id: {exc}")
    return {"record_id": new_id, "form": form, "status": "SYNCED", "created": not record_id,
            "old_draft": old_draft if old_draft != new_id else None,
            "pre_induction_id": pre_id, "sow": sow_info,
            "pushed_by": pushed_by_status, "hidden_fields": hidden}
