"""Opt-in fixtures: only tests that ask for `api` / `db_session` get the app.

The existing unit tests build their own engines and are unaffected.
"""
import pytest

from tests import harness


def pytest_configure(config):
    for name, doc in (("integration", "API-level tests through FastAPI TestClient"),
                      ("system", "real uvicorn process over HTTP"),
                      ("acceptance", "end-to-end user stories from the README")):
        config.addinivalue_line("markers", f"{name}: {doc}")


@pytest.fixture
def db_session(monkeypatch):
    """In-memory DB wired into every place the app opens a session."""
    import app.database as database
    from app.agents import doc_check_queue

    engine = harness.make_engine()
    Session = harness.sessionmaker(bind=engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", Session)
    monkeypatch.setattr(doc_check_queue, "SessionLocal", Session)
    harness.apply_offline_settings(monkeypatch, harness.fresh_scratch("uploads"))
    session = Session()
    yield session, Session
    session.close()
    engine.dispose()


@pytest.fixture
def api(db_session):
    from fastapi.testclient import TestClient

    from app.database import get_db
    from app.main import app

    session, Session = db_session
    harness.seed_admins(session)

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _get_db
    with TestClient(app) as client:
        yield harness.Api(client)
    app.dependency_overrides.clear()
