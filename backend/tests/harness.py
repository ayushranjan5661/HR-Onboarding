"""Shared harness for the integration, system and acceptance suites.

Runs the real FastAPI app (every router, auth guard and scope rule) against a
throwaway SQLite database. Nothing leaves the machine: Azure OpenAI agents,
OCR document checks and telemetry are switched off, and no test calls Zoho.
"""
import io
import json
import os
import shutil
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models import HRUser
from app.security import hash_password

TEST_ROOT = Path(__file__).resolve().parent
SCRATCH = TEST_ROOT / ".scratch"          # gitignored; wiped by each fixture

PASSWORD = "Str0ng!Pass"
MASTER_EMAIL = "master@example.com"
SUPER_EMAIL = "super@example.com"

# Minimal valid PDF: passes the upload magic-byte sniff, no image files on disk.
PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"

# Settings that would otherwise reach the network, OCR or the telemetry logs.
OFFLINE_SETTINGS = {
    "AI_MAPPING_ENABLED": False,
    "AI_INSIGHTS_ENABLED": False,
    "AI_REPORT_ENABLED": False,
    "DOC_VALIDATION_MODE": "off",
    "ZOHO_VERIFY_ADDED_BY": False,
}


def make_engine(url: str = "sqlite://"):
    kw = {"connect_args": {"check_same_thread": False}}
    if url == "sqlite://":
        kw["poolclass"] = StaticPool
    engine = create_engine(url, **kw)
    Base.metadata.create_all(engine)
    return engine


def seed_admins(session) -> dict:
    """The two seeded accounts init_db.py creates: Master Admin + Super Admin."""
    master = HRUser(name="Master Admin", email=MASTER_EMAIL, employee_id="M001",
                    password_hash=hash_password(PASSWORD), role="MASTER_ADMIN")
    sup = HRUser(name="Super Admin", email=SUPER_EMAIL, employee_id="S001",
                 password_hash=hash_password(PASSWORD), role="SUPER_ADMIN")
    session.add_all([master, sup])
    session.commit()
    return {"master": master.id, "super": sup.id}


def fresh_scratch(name: str) -> Path:
    path = SCRATCH / name
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)
    return path


def pdf(name: str = "doc.pdf"):
    return (name, io.BytesIO(PDF_BYTES), "application/pdf")


def cif_form(**overrides) -> dict:
    """A plausible CIF: profile, one education row, one employment row."""
    data = {
        "full_name": "Ravi Kumar",
        "contact_number": "9876543210",
        "date_of_birth": "15/08/1995",
        "employment_details": json.dumps([{
            "company_name": "Acme Ltd", "designation": "Engineer",
            "from_date": "01/06/2018", "to_date": "31/05/2024",
            "reason_for_leaving": "Growth",
        }]),
    }
    data.update(overrides)
    return data


class Api:
    """Thin wrapper over an httpx/TestClient-like client with token helpers."""

    def __init__(self, client):
        self.c = client

    # --- auth ---------------------------------------------------------------
    def staff_login(self, email, password=PASSWORD):
        r = self.c.post("/auth/staff/login", json={"email": email, "password": password})
        assert r.status_code == 200, r.text
        return r.json()

    def staff_headers(self, email, password=PASSWORD):
        return {"Authorization": f"Bearer {self.staff_login(email, password)['access_token']}"}

    def candidate_headers_from_link(self, invite: dict):
        token = invite["login_url"].split("token=")[1].split("&")[0]
        r = self.c.post("/auth/candidate/invite-token", json={"token": token})
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json()['access_token']}"}

    # --- staff setup ----------------------------------------------------------
    def create_staff(self, admin_h, name, email, role, manager_id=None, employee_id=None):
        r = self.c.post("/admin/staff", headers=admin_h, json={
            "name": name, "email": email, "employee_id": employee_id or email.split("@")[0],
            "role": role, "manager_id": manager_id})
        assert r.status_code == 200, r.text
        return r.json()

    def activate(self, email, temp_password, new_password=PASSWORD):
        """First login: change the generated password, return working headers."""
        h = self.staff_headers(email, temp_password)
        r = self.c.post("/auth/staff/change-password", headers=h, json={
            "current_password": temp_password, "new_password": new_password})
        assert r.status_code == 200, r.text
        return self.staff_headers(email, new_password)

    # --- candidate flow -------------------------------------------------------
    def invite(self, hr_h, email, ctype="EXPERIENCED", name="Ravi Kumar", **extra):
        r = self.c.post("/hr/candidates", headers=hr_h, json={
            "name": name, "email": email, "candidate_type": ctype, **extra})
        assert r.status_code == 200, r.text
        return r.json()

    def submit_cif(self, cand_h, **overrides):
        return self.c.post("/candidate/forms/cif", headers=cand_h, data=cif_form(**overrides))

    def submit_documents(self, cand_h):
        return self.c.post("/candidate/forms/DOCUMENT_COLLECTION/submit", headers=cand_h,
                           files={"passport_size_photo": pdf("photo.pdf"),
                                  "aadhar_card": pdf("aadhar.pdf")})

    def submission_id(self, hr_h, cid, form_type):
        detail = self.c.get(f"/hr/candidates/{cid}", headers=hr_h).json()
        for s in detail["submissions"]:
            if s["form_type"] == form_type:
                return s["id"]
        raise AssertionError(f"{form_type} not on candidate {cid}: {detail['submissions']}")

    def form_status(self, cand_h, form_type):
        forms = self.c.get("/candidate/me/status", headers=cand_h).json()["forms"]
        return next((f["status"] for f in forms if f["form_type"] == form_type), None)

    def review(self, hr_h, cid, form_type, decision="APPROVED"):
        sid = self.submission_id(hr_h, cid, form_type)
        return self.c.post(f"/hr/submissions/{sid}/review", headers=hr_h,
                           json={"decision": decision})


def apply_offline_settings(monkeypatch, upload_dir: Path):
    from app.config import settings
    for key, value in OFFLINE_SETTINGS.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(upload_dir))
    monkeypatch.setenv("TELEMETRY_ENABLED", "false")


def offline_env(db_url: str, upload_dir: Path) -> dict:
    """Environment for a real uvicorn process (system tests)."""
    env = dict(os.environ)
    env.update({k: str(v).lower() if isinstance(v, bool) else str(v)
                for k, v in OFFLINE_SETTINGS.items()})
    env.update({"DATABASE_URL": db_url, "UPLOAD_DIR": str(upload_dir),
                "TELEMETRY_ENABLED": "false", "JWT_SECRET_KEY": "system-test-secret"})
    return env
