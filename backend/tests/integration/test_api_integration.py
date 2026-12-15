"""Integration: routers + auth guards + scope + DB, through FastAPI TestClient.

Each test checks how two or more components work together (e.g. the JWT from
/auth reaching a guard in deps.py that re-reads the role from the database).
"""
import pytest

from tests.harness import MASTER_EMAIL, PASSWORD, SUPER_EMAIL

pytestmark = pytest.mark.integration


# --- Auth --------------------------------------------------------------------

def test_health(api):
    assert api.c.get("/").json()["status"] == "ok"


def test_staff_login_returns_role_and_token(api):
    body = api.staff_login(SUPER_EMAIL)
    assert body["role"] == "SUPER_ADMIN" and body["access_token"]


@pytest.mark.parametrize("email,password", [(SUPER_EMAIL, "wrong-pass"),
                                            ("nobody@example.com", PASSWORD)])
def test_staff_login_rejects_bad_credentials(api, email, password):
    r = api.c.post("/auth/staff/login", json={"email": email, "password": password})
    assert r.status_code == 401


def test_protected_routes_need_a_token(api):
    for path in ("/hr/candidates", "/admin/staff", "/candidate/me/status", "/admin/dashboard"):
        assert api.c.get(path).status_code == 401, path


def test_garbage_token_is_401(api):
    h = {"Authorization": "Bearer not-a-jwt"}
    assert api.c.get("/hr/candidates", headers=h).status_code == 401


def test_candidate_token_cannot_call_staff_routes(api):
    hr = api.staff_headers(SUPER_EMAIL)
    cand = api.candidate_headers_from_link(api.invite(hr, "c1@example.com"))
    assert api.c.get("/hr/candidates", headers=cand).status_code == 401
    assert api.c.get("/candidate/me/status", headers=hr).status_code == 401


def test_new_staff_must_reset_password_first(api):
    sup = api.staff_headers(SUPER_EMAIL)
    created = api.create_staff(sup, "Mona Manager", "mgr@example.com", "MANAGER")
    first = api.staff_headers("mgr@example.com", created["temp_password"])
    r = api.c.get("/hr/candidates", headers=first)
    assert r.status_code == 403 and r.json()["detail"] == "PASSWORD_RESET_REQUIRED"
    assert api.c.get("/auth/staff/me", headers=first).status_code == 200   # allowed
    h = api.activate("mgr@example.com", created["temp_password"])
    assert api.c.get("/hr/candidates", headers=h).status_code == 200


def test_change_password_rules(api):
    h = api.staff_headers(SUPER_EMAIL)
    url = "/auth/staff/change-password"
    assert api.c.post(url, headers=h, json={"current_password": "bad",
                                            "new_password": "Another1!"}).status_code == 400
    assert api.c.post(url, headers=h, json={"current_password": PASSWORD,
                                            "new_password": "short"}).status_code == 400
    assert api.c.post(url, headers=h, json={"current_password": PASSWORD,
                                            "new_password": PASSWORD}).status_code == 400


def test_deactivated_staff_lose_access_immediately(api):
    sup = api.staff_headers(SUPER_EMAIL)
    created = api.create_staff(sup, "Hari HR", "hr1@example.com", "HR")
    h = api.activate("hr1@example.com", created["temp_password"])
    r = api.c.patch(f"/admin/staff/{created['staff']['id']}", headers=sup,
                    json={"is_active": False})
    assert r.status_code == 200, r.text
    assert api.c.get("/hr/candidates", headers=h).status_code == 401


# --- Role guards ---------------------------------------------------------------

def test_dashboard_and_agents_are_master_admin_only(api):
    master = api.staff_headers(MASTER_EMAIL)
    sup = api.staff_headers(SUPER_EMAIL)
    assert api.c.get("/admin/dashboard", headers=master).status_code == 200
    assert api.c.get("/admin/agents", headers=master).status_code == 200
    assert api.c.get("/admin/dashboard", headers=sup).status_code == 403
    assert api.c.get("/admin/agents", headers=sup).status_code == 403


def test_hr_cannot_use_admin_or_manager_routes(api):
    sup = api.staff_headers(SUPER_EMAIL)
    created = api.create_staff(sup, "Hari HR", "hr1@example.com", "HR")
    h = api.activate("hr1@example.com", created["temp_password"])
    assert api.c.get("/admin/staff", headers=h).status_code == 403
    assert api.c.get("/manager/team", headers=h).status_code == 403


def test_super_admin_never_sees_master_admin(api):
    sup = api.staff_headers(SUPER_EMAIL)
    emails = {u["email"] for u in api.c.get("/admin/staff", headers=sup).json()}
    assert SUPER_EMAIL in emails and MASTER_EMAIL not in emails


def test_only_master_admin_creates_super_admins(api):
    sup = api.staff_headers(SUPER_EMAIL)
    r = api.c.post("/admin/staff", headers=sup, json={
        "name": "X", "email": "x@example.com", "employee_id": "X1", "role": "SUPER_ADMIN"})
    assert r.status_code in (400, 403)
    master = api.staff_headers(MASTER_EMAIL)
    assert api.create_staff(master, "S2", "s2@example.com", "SUPER_ADMIN")["temp_password"]


# --- Candidate scope ------------------------------------------------------------

def _team(api):
    """Super Admin -> Manager -> two HRs. Returns headers + ids."""
    sup = api.staff_headers(SUPER_EMAIL)
    m = api.create_staff(sup, "Mona Manager", "mgr@example.com", "MANAGER")
    mid = m["staff"]["id"]
    a = api.create_staff(sup, "Asha HR", "asha@example.com", "HR", manager_id=mid)
    b = api.create_staff(sup, "Bala HR", "bala@example.com", "HR", manager_id=mid)
    return {
        "sup": sup,
        "mgr": api.activate("mgr@example.com", m["temp_password"]),
        "asha": api.activate("asha@example.com", a["temp_password"]),
        "bala": api.activate("bala@example.com", b["temp_password"]),
        "asha_id": a["staff"]["id"], "bala_id": b["staff"]["id"],
    }


def test_hr_sees_only_own_candidates_and_gets_404_otherwise(api):
    t = _team(api)
    cid = api.invite(t["asha"], "c1@example.com")["candidate_id"]
    assert [c["id"] for c in api.c.get("/hr/candidates", headers=t["asha"]).json()] == [cid]
    assert api.c.get("/hr/candidates", headers=t["bala"]).json() == []
    for method, path in (("get", f"/hr/candidates/{cid}"),
                         ("post", f"/hr/candidates/{cid}/approve"),
                         ("post", f"/hr/candidates/{cid}/reject"),
                         ("delete", f"/hr/candidates/{cid}")):
        kw = {"json": {}} if method == "post" else {}
        r = getattr(api.c, method)(path, headers=t["bala"], **kw)
        assert r.status_code == 404, (path, r.status_code)


def test_manager_and_super_admin_see_team_candidates(api):
    t = _team(api)
    cid = api.invite(t["asha"], "c1@example.com")["candidate_id"]
    for who in ("mgr", "sup"):
        ids = [c["id"] for c in api.c.get("/hr/candidates", headers=t[who]).json()]
        assert cid in ids, who


def test_manager_reassigns_within_team(api):
    t = _team(api)
    cid = api.invite(t["asha"], "c1@example.com")["candidate_id"]
    r = api.c.post(f"/manager/candidates/{cid}/assign", headers=t["mgr"],
                   json={"assigned_hr_id": t["bala_id"]})
    assert r.status_code == 200, r.text
    assert api.c.get(f"/hr/candidates/{cid}", headers=t["bala"]).status_code == 200
    assert api.c.get(f"/hr/candidates/{cid}", headers=t["asha"]).status_code == 404


def test_staff_with_candidates_cannot_be_deleted(api):
    t = _team(api)
    api.invite(t["asha"], "c1@example.com")
    r = api.c.delete(f"/admin/staff/{t['asha_id']}", headers=t["sup"])
    assert r.status_code == 400


def test_staff_changes_are_audited(api):
    t = _team(api)
    actions = {e["action"] for e in api.c.get("/admin/audit", headers=t["sup"]).json()}
    assert actions, "no staff audit rows written"


# --- Invites --------------------------------------------------------------------

def test_duplicate_invite_rejected(api):
    h = api.staff_headers(SUPER_EMAIL)
    api.invite(h, "c1@example.com")
    r = api.c.post("/hr/candidates", headers=h, json={"name": "X", "email": "c1@example.com"})
    assert r.status_code == 400


def test_invite_validates_email(api):
    h = api.staff_headers(SUPER_EMAIL)
    r = api.c.post("/hr/candidates", headers=h, json={"name": "X", "email": "not-an-email"})
    assert r.status_code == 422


def test_candidate_password_login_works(api):
    h = api.staff_headers(SUPER_EMAIL)
    inv = api.invite(h, "c1@example.com")
    r = api.c.post("/auth/candidate/login",
                   json={"email": "c1@example.com", "password": inv["temp_password"]})
    assert r.status_code == 200 and r.json()["role"] == "candidate"


def test_regenerated_link_kills_old_one(api):
    h = api.staff_headers(SUPER_EMAIL)
    inv = api.invite(h, "c1@example.com")
    old = inv["login_url"].split("token=")[1].split("&")[0]
    r = api.c.post(f"/hr/candidates/{inv['candidate_id']}/regenerate-link", headers=h)
    assert r.status_code == 200, r.text
    assert api.c.post("/auth/candidate/invite-token", json={"token": old}).status_code == 401


def test_expired_link_rejected(api, db_session):
    from datetime import datetime, timedelta, timezone

    from app.models import Candidate
    h = api.staff_headers(SUPER_EMAIL)
    inv = api.invite(h, "c1@example.com")
    session, _ = db_session
    c = session.get(Candidate, inv["candidate_id"])
    c.invite_token_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    session.commit()
    token = inv["login_url"].split("token=")[1].split("&")[0]
    r = api.c.post("/auth/candidate/invite-token", json={"token": token})
    assert r.status_code == 401 and "expired" in r.json()["detail"]


def test_delete_invitation_removes_candidate(api):
    h = api.staff_headers(SUPER_EMAIL)
    inv = api.invite(h, "c1@example.com")
    assert api.c.delete(f"/hr/candidates/{inv['candidate_id']}", headers=h).status_code == 200
    assert api.c.get(f"/hr/candidates/{inv['candidate_id']}", headers=h).status_code == 404


# --- Form gates -----------------------------------------------------------------

def test_cif_rejects_bad_date_and_writes_nothing(api):
    h = api.staff_headers(SUPER_EMAIL)
    cand = api.candidate_headers_from_link(api.invite(h, "c1@example.com"))
    r = api.submit_cif(cand, date_of_birth="08/22/1995")   # month 22: US-shaped
    assert r.status_code == 400
    assert api.form_status(cand, "CIF") == "PENDING"


def test_cif_is_one_shot(api):
    h = api.staff_headers(SUPER_EMAIL)
    cand = api.candidate_headers_from_link(api.invite(h, "c1@example.com"))
    assert api.submit_cif(cand).status_code == 200
    assert api.submit_cif(cand).status_code == 400


def test_review_endpoint_refuses_cif_and_unsubmitted_forms(api):
    h = api.staff_headers(SUPER_EMAIL)
    inv = api.invite(h, "c1@example.com")
    cand = api.candidate_headers_from_link(inv)
    api.submit_cif(cand)
    cid = inv["candidate_id"]
    assert api.review(h, cid, "CIF").status_code == 400
    api.c.post(f"/hr/candidates/{cid}/approve", headers=h, json={})
    assert api.review(h, cid, "DOCUMENT_COLLECTION").status_code == 400   # still LOCKED
    sid = api.submission_id(h, cid, "DOCUMENT_COLLECTION")
    r = api.c.post(f"/hr/submissions/{sid}/review", headers=h, json={"decision": "PENDING"})
    assert r.status_code == 400


def test_upload_type_is_sniffed(api):
    h = api.staff_headers(SUPER_EMAIL)
    inv = api.invite(h, "c1@example.com")
    cand = api.candidate_headers_from_link(inv)
    api.submit_cif(cand)
    api.c.post(f"/hr/candidates/{inv['candidate_id']}/approve", headers=h, json={})
    api.c.post(f"/hr/candidates/{inv['candidate_id']}/forms/DOCUMENT_COLLECTION/send", headers=h)
    import io
    fake = ("aadhar.pdf", io.BytesIO(b"MZ\x90\x00 not a pdf"), "application/pdf")
    r = api.c.post("/candidate/forms/DOCUMENT_COLLECTION/submit", headers=cand,
                   files={"passport_size_photo": fake, "aadhar_card": fake})
    assert r.status_code in (400, 415), r.text
    assert api.form_status(cand, "DOCUMENT_COLLECTION") == "PENDING"


def test_missing_required_documents_rejected(api):
    h = api.staff_headers(SUPER_EMAIL)
    inv = api.invite(h, "c1@example.com")
    cand = api.candidate_headers_from_link(inv)
    api.submit_cif(cand)
    api.c.post(f"/hr/candidates/{inv['candidate_id']}/approve", headers=h, json={})
    api.c.post(f"/hr/candidates/{inv['candidate_id']}/forms/DOCUMENT_COLLECTION/send", headers=h)
    r = api.c.post("/candidate/forms/DOCUMENT_COLLECTION/submit", headers=cand, data={})
    assert r.status_code == 400 and "Missing required documents" in r.json()["detail"]


def test_retired_declaration_form_is_gone(api):
    h = api.staff_headers(SUPER_EMAIL)
    cand = api.candidate_headers_from_link(api.invite(h, "c1@example.com"))
    assert api.c.post("/candidate/forms/DECLARATION/submit", headers=cand).status_code == 410


def test_zoho_push_refused_before_approval(api):
    h = api.staff_headers(SUPER_EMAIL)
    cid = api.invite(h, "c1@example.com")["candidate_id"]
    r = api.c.post(f"/hr/candidates/{cid}/zoho/push", headers=h)
    assert r.status_code == 400   # stage gate fires before any Zoho call
