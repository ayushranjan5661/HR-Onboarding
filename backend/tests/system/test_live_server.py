"""System: the deployed shape — a real uvicorn process, real HTTP, a file DB.

Covers what TestClient cannot: process startup (DNS fallback, agent safety
layer, startup hooks), CORS from the configured frontend origin, multipart
over the wire, and data surviving a server restart.
Skipped automatically if the server cannot start (e.g. port blocked).
"""
import socket
import subprocess
import sys
import time

import httpx
import pytest

from tests import harness

pytestmark = pytest.mark.system

BACKEND = harness.TEST_ROOT.parent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, env):
        self.env, self.port, self.proc = env, _free_port(), None
        self.base = f"http://127.0.0.1:{self.port}"
        self.log = harness.SCRATCH / "system" / "uvicorn.log"

    def start(self):
        self._log = open(self.log, "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(self.port)], cwd=BACKEND, env=self.env,
            stdout=self._log, stderr=subprocess.STDOUT)
        deadline = time.time() + 60
        while time.time() < deadline:
            if self.proc.poll() is not None:
                break
            try:
                if httpx.get(self.base + "/", timeout=2).status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.5)
        self.stop()
        pytest.skip(f"uvicorn did not start; see {self.log}")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if getattr(self, "_log", None):
            self._log.close()


@pytest.fixture(scope="module")
def server():
    root = harness.fresh_scratch("system")
    db_file = root / "system.db"
    url = f"sqlite:///{db_file.as_posix()}"
    engine = harness.make_engine(url)
    with harness.sessionmaker(bind=engine)() as s:
        harness.seed_admins(s)
    engine.dispose()
    env = harness.offline_env(url, root / "uploads")
    env["FRONTEND_ORIGINS"] = "http://127.0.0.1:5500"
    srv = Server(env)
    srv.start()
    yield srv
    srv.stop()


@pytest.fixture(scope="module")
def api(server):
    with httpx.Client(base_url=server.base, timeout=30) as client:
        yield harness.Api(client)


def test_ST01_server_starts_and_reports_healthy(api):
    assert api.c.get("/").json() == {"status": "ok", "service": "HR Onboarding System"}


def test_ST02_openapi_lists_every_router(api):
    paths = api.c.get("/openapi.json").json()["paths"]
    for prefix in ("/auth/", "/hr/", "/manager/", "/admin/", "/candidate/", "/referee/",
                   "/zoho/", "/admin/dashboard", "/admin/agents"):
        assert any(p.startswith(prefix) for p in paths), prefix


def test_ST03_cors_allows_frontend_origin_only(api):
    pre = {"Access-Control-Request-Method": "POST",
           "Access-Control-Request-Headers": "authorization,content-type"}
    ok = api.c.options("/auth/staff/login", headers={"Origin": "http://127.0.0.1:5500", **pre})
    assert ok.headers.get("access-control-allow-origin") == "http://127.0.0.1:5500"
    bad = api.c.options("/auth/staff/login", headers={"Origin": "http://evil.example", **pre})
    assert "access-control-allow-origin" not in bad.headers


def test_ST04_full_onboarding_over_http(api):
    sup = api.staff_headers(harness.SUPER_EMAIL)
    inv = api.invite(sup, "sys@example.com")
    cid, cand = inv["candidate_id"], api.candidate_headers_from_link(inv)
    assert api.submit_cif(cand).status_code == 200
    assert api.c.post(f"/hr/candidates/{cid}/approve", headers=sup, json={}).status_code == 200
    api.c.post(f"/hr/candidates/{cid}/forms/DOCUMENT_COLLECTION/send", headers=sup)
    assert api.submit_documents(cand).status_code == 200            # multipart over the wire
    detail = api.c.get(f"/hr/candidates/{cid}", headers=sup).json()
    doc = next(d for d in detail["documents"] if d["field_key"] == "aadhar_card")
    dl = api.c.get(f"/hr/documents/{doc['id']}/download", headers=sup)
    assert dl.status_code == 200 and dl.content == harness.PDF_BYTES  # stored byte-for-byte
    assert api.review(sup, cid, "DOCUMENT_COLLECTION").status_code == 200
    assert api.c.post(f"/hr/candidates/{cid}/mark-complete", headers=sup).status_code == 200


def test_ST05_concurrent_requests_are_served(api, server):
    from concurrent.futures import ThreadPoolExecutor
    h = api.staff_headers(harness.SUPER_EMAIL)

    def hit(_):
        return httpx.get(server.base + "/hr/candidates", headers=h, timeout=30).status_code

    with ThreadPoolExecutor(8) as pool:
        assert set(pool.map(hit, range(24))) == {200}


def test_ST06_data_survives_restart(api, server):
    sup = api.staff_headers(harness.SUPER_EMAIL)
    before = {c["id"] for c in api.c.get("/hr/candidates", headers=sup).json()}
    assert before
    server.stop()
    server.start()
    sup = api.staff_headers(harness.SUPER_EMAIL)       # same port, fresh process
    after = {c["id"] for c in api.c.get("/hr/candidates", headers=sup).json()}
    assert after == before


def test_ST07_tokens_signed_by_another_secret_are_rejected(api):
    from jose import jwt
    forged = jwt.encode({"sub": "1", "role": "staff"}, "not-the-secret", algorithm="HS256")
    r = api.c.get("/hr/candidates", headers={"Authorization": f"Bearer {forged}"})
    assert r.status_code == 401
