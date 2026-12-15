"""Acceptance: the README's onboarding stories, end to end, as each user sees them.

Every test is one story with its acceptance criteria written as the asserts.
The app runs offline (no Azure OpenAI, OCR or Zoho), see tests/harness.py.
"""
import json

import pytest

from tests.harness import MASTER_EMAIL, SUPER_EMAIL

pytestmark = pytest.mark.acceptance


def _hr(api):
    """A Manager's team with one HR Executive, ready to work."""
    sup = api.staff_headers(SUPER_EMAIL)
    m = api.create_staff(sup, "Mona Manager", "mgr@example.com", "MANAGER")
    hr = api.create_staff(sup, "Asha HR", "asha@example.com", "HR", manager_id=m["staff"]["id"])
    return api.activate("asha@example.com", hr["temp_password"])


def _stage(api, h, cid):
    return api.c.get(f"/hr/candidates/{cid}", headers=h).json()["stage"]


def _ref_check_form():
    return {"candidate_name": "Priya S", "reference_check_date": "01/12/2026",
            "position_applied_for": "Trainee Engineer",
            "ref1_name": "Dr A", "ref1_title": "Professor", "ref1_email": "a@college.example",
            "ref1_phone": "9000000001",
            "ref2_name": "Dr B", "ref2_title": "HOD", "ref2_email": "b@college.example",
            "ref2_phone": "9000000002", "declaration_accepted": "Yes"}


def test_AT01_permanent_hire_completes_onboarding(api):
    """As HR I invite a Permanent hire, review each form, and close onboarding."""
    hr = _hr(api)
    inv = api.invite(hr, "ravi@example.com", "EXPERIENCED")
    cid = inv["candidate_id"]
    assert inv["temp_password"] and "token=" in inv["login_url"]          # HR gets credentials

    cand = api.candidate_headers_from_link(inv)                          # one-click link signs in
    assert api.form_status(cand, "CIF") == "PENDING"
    assert api.submit_cif(cand).status_code == 200
    assert _stage(api, hr, cid) == "CIF_SUBMITTED"

    r = api.c.post(f"/hr/candidates/{cid}/approve", headers=hr, json={})
    assert r.status_code == 200 and "not sent automatically" in r.json()["detail"]
    assert api.form_status(cand, "DOCUMENT_COLLECTION") in (None, "LOCKED")   # nothing auto-sent
    assert api.submit_documents(cand).status_code == 400

    assert api.c.post(f"/hr/candidates/{cid}/forms/DOCUMENT_COLLECTION/send",
                      headers=hr).status_code == 200
    assert api.form_status(cand, "DOCUMENT_COLLECTION") == "PENDING"
    assert api.submit_documents(cand).status_code == 200
    assert api.submit_documents(cand).status_code == 400                  # locks on submit

    # Cannot finish before the documents are approved.
    assert api.c.post(f"/hr/candidates/{cid}/mark-complete", headers=hr).status_code == 400
    assert api.review(hr, cid, "DOCUMENT_COLLECTION").status_code == 200
    assert api.c.post(f"/hr/candidates/{cid}/mark-complete", headers=hr).status_code == 200
    assert _stage(api, hr, cid) == "ONBOARDING_COMPLETE"
    assert api.c.get("/candidate/me/status", headers=cand).json()["stage"] == "ONBOARDING_COMPLETE"


def test_AT02_fresher_flow_enforces_reference_check_before_bgv(api):
    """Fresher: CIF -> Documents -> Reference Check -> BGV, strictly in order."""
    hr = _hr(api)
    inv = api.invite(hr, "priya@example.com", "FRESHER", name="Priya S")
    cid, cand = inv["candidate_id"], api.candidate_headers_from_link(inv)
    api.submit_cif(cand)
    api.c.post(f"/hr/candidates/{cid}/approve", headers=hr, json={})

    send = lambda f: api.c.post(f"/hr/candidates/{cid}/forms/{f}/send", headers=hr)
    assert send("REFERENCE_CHECK").status_code == 400      # documents not approved yet
    assert send("BGV").status_code == 400
    send("DOCUMENT_COLLECTION")
    api.submit_documents(cand)
    api.review(hr, cid, "DOCUMENT_COLLECTION")

    assert send("BGV").status_code == 400                  # reference check first
    assert send("REFERENCE_CHECK").status_code == 200
    r = api.c.post("/candidate/forms/REFERENCE_CHECK/submit", headers=cand,
                   data=_ref_check_form())
    assert r.status_code == 200, r.text
    assert api.review(hr, cid, "REFERENCE_CHECK").status_code == 200
    assert send("BGV").status_code == 200
    assert api.form_status(cand, "BGV") == "PENDING"


def test_AT03_permanent_hire_never_gets_reference_check(api):
    hr = _hr(api)
    inv = api.invite(hr, "ravi@example.com", "EXPERIENCED")
    cid, cand = inv["candidate_id"], api.candidate_headers_from_link(inv)
    api.submit_cif(cand)
    api.c.post(f"/hr/candidates/{cid}/approve", headers=hr, json={})
    r = api.c.post(f"/hr/candidates/{cid}/forms/REFERENCE_CHECK/send", headers=hr)
    assert r.status_code == 400


def test_AT04_rejection_stops_the_flow(api):
    """Reject at the CIF gate: nothing further can be sent or submitted."""
    hr = _hr(api)
    inv = api.invite(hr, "ravi@example.com")
    cid, cand = inv["candidate_id"], api.candidate_headers_from_link(inv)
    api.submit_cif(cand)
    r = api.c.post(f"/hr/candidates/{cid}/reject", headers=hr, json={"reason": "Not a fit"})
    assert r.status_code == 200
    status = api.c.get("/candidate/me/status", headers=cand).json()
    assert status["stage"] == "REJECTED"                     # candidate can still see status
    assert api.c.post(f"/hr/candidates/{cid}/forms/DOCUMENT_COLLECTION/send",
                      headers=hr).status_code == 400
    assert api.c.post(f"/hr/candidates/{cid}/approve", headers=hr, json={}).status_code == 400
    assert api.submit_documents(cand).status_code == 400


def test_AT05_hr_can_withdraw_an_unfilled_form(api):
    hr = _hr(api)
    inv = api.invite(hr, "ravi@example.com")
    cid, cand = inv["candidate_id"], api.candidate_headers_from_link(inv)
    api.submit_cif(cand)
    api.c.post(f"/hr/candidates/{cid}/approve", headers=hr, json={})
    api.c.post(f"/hr/candidates/{cid}/forms/DOCUMENT_COLLECTION/send", headers=hr)
    assert api.c.post(f"/hr/candidates/{cid}/forms/DOCUMENT_COLLECTION/unsend",
                      headers=hr).status_code == 200
    assert api.submit_documents(cand).status_code == 400
    # Once submitted it cannot be withdrawn.
    api.c.post(f"/hr/candidates/{cid}/forms/DOCUMENT_COLLECTION/send", headers=hr)
    api.submit_documents(cand)
    assert api.c.post(f"/hr/candidates/{cid}/forms/DOCUMENT_COLLECTION/unsend",
                      headers=hr).status_code == 400


def test_AT06_correcting_a_submitted_value_is_single_use_and_audited(api):
    """HR opens one value; the candidate fixes it with a reason; HR sees history."""
    hr = _hr(api)
    inv = api.invite(hr, "ravi@example.com")
    cid, cand = inv["candidate_id"], api.candidate_headers_from_link(inv)
    api.submit_cif(cand, contact_number="1111111111")

    grantable = api.c.get(f"/hr/candidates/{cid}/edit-access", headers=hr).json()["grantable"]
    target = next(i for items in grantable.values() for i in items
                  if i["field_kind"] == "FIELD" and i["field_name"] == "contact_number")
    r = api.c.post(f"/hr/candidates/{cid}/edit-access", headers=hr,
                   json={"grants": [target], "hr_note": "Please fix your phone"})
    assert r.status_code == 200 and r.json()["granted"] == 1

    perms = api.c.get("/candidate/me/edit-access", headers=cand).json()["permissions"]
    assert len(perms) == 1 and perms[0]["hr_note"] == "Please fix your phone"
    changes = json.dumps([{"permission_id": perms[0]["id"], "new_value": "9876543210"}])

    r = api.c.post("/candidate/me/edit-access/apply", headers=cand,
                   data={"changes": changes, "reason": "x"})
    assert r.status_code == 400                               # a reason is required
    r = api.c.post("/candidate/me/edit-access/apply", headers=cand,
                   data={"changes": changes, "reason": "Typo in my number"})
    assert r.status_code == 200, r.text
    assert api.c.get("/candidate/me/edit-access", headers=cand).json()["permissions"] == []
    r = api.c.post("/candidate/me/edit-access/apply", headers=cand,
                   data={"changes": changes, "reason": "Again please"})
    assert r.status_code in (400, 404)                        # grant was single-use

    audit = api.c.get(f"/hr/candidates/{cid}/audit", headers=hr).json()
    entry = next(e for e in audit if e["field_name"].endswith("contact_number"))
    assert (entry["old_value"], entry["new_value"]) == ("1111111111", "9876543210")
    assert entry["reason"] == "Typo in my number" and entry["actor_role"] == "CANDIDATE"
    # The audit trail is HR-only.
    assert api.c.get(f"/hr/candidates/{cid}/audit", headers=cand).status_code == 401


def test_AT07_on_demand_consultant_fills_only_the_consultant_form(api):
    hr = _hr(api)
    inv = api.invite(hr, "con@example.com", "ONDEMAND", name="Kiran C")
    cid, cand = inv["candidate_id"], api.candidate_headers_from_link(inv)
    assert api.form_status(cand, "ONDEMAND") == "PENDING"
    assert api.submit_cif(cand).status_code == 404          # no CIF for them
    from tests.harness import pdf
    r = api.c.post("/candidate/forms/ONDEMAND/submit", headers=cand,
                   data={"full_name": "Kiran C", "email": "con@example.com",
                         "contact_number": "9000000003", "date_of_birth": "02/02/1990"},
                   files={"aadhar_card": pdf(), "passport_size_photo": pdf()})
    assert r.status_code == 200, r.text
    assert api.c.post(f"/hr/candidates/{cid}/forms/DOCUMENT_COLLECTION/send",
                      headers=hr).status_code == 400
    assert api.c.post(f"/hr/candidates/{cid}/approve", headers=hr, json={}).status_code == 200
    assert api.c.post(f"/hr/candidates/{cid}/mark-complete", headers=hr).status_code == 200
    assert _stage(api, hr, cid) == "ONBOARDING_COMPLETE"


def test_AT08_staff_only_see_their_own_scope(api):
    """HR sees own candidates; another team gets 404; Master Admin sees the dashboard."""
    sup = api.staff_headers(SUPER_EMAIL)
    teams = []
    for n in (1, 2):
        m = api.create_staff(sup, f"M{n}", f"m{n}@example.com", "MANAGER")
        h = api.create_staff(sup, f"H{n}", f"h{n}@example.com", "HR", manager_id=m["staff"]["id"])
        teams.append((api.activate(f"m{n}@example.com", m["temp_password"]),
                      api.activate(f"h{n}@example.com", h["temp_password"])))
    cid = api.invite(teams[0][1], "c@example.com")["candidate_id"]
    assert api.c.get(f"/hr/candidates/{cid}", headers=teams[0][0]).status_code == 200  # own mgr
    assert api.c.get(f"/hr/candidates/{cid}", headers=teams[1][0]).status_code == 404  # other mgr
    assert api.c.get(f"/hr/candidates/{cid}", headers=teams[1][1]).status_code == 404  # other HR
    master = api.staff_headers(MASTER_EMAIL)
    dash = api.c.get("/admin/dashboard", headers=master)
    assert dash.status_code == 200 and dash.json()
    assert api.c.get("/admin/dashboard", headers=teams[0][0]).status_code == 403


def test_AT09_hr_downloads_cif_pdf(api):
    hr = _hr(api)
    inv = api.invite(hr, "ravi@example.com")
    api.submit_cif(api.candidate_headers_from_link(inv))
    r = api.c.get(f"/hr/candidates/{inv['candidate_id']}/cif/pdf", headers=hr)
    assert r.status_code == 200 and r.content.startswith(b"%PDF")


def test_AT10_master_admin_pauses_and_resumes_an_agent(api):
    master = api.staff_headers(MASTER_EMAIL)
    agents = api.c.get("/admin/agents", headers=master).json()
    agent_id = agents[0]["agent_id"] if "agent_id" in agents[0] else agents[0]["id"]
    r = api.c.post(f"/admin/agents/{agent_id}/pause", headers=master,
                   json={"reason": "Acceptance test"})
    assert r.status_code == 200, r.text
    assert api.c.post(f"/admin/agents/{agent_id}/resume", headers=master,
                      json={"reason": "Done"}).status_code == 200
    sup = api.staff_headers(SUPER_EMAIL)
    assert api.c.post(f"/admin/agents/{agent_id}/pause", headers=sup,
                      json={"reason": "no"}).status_code == 403
