import os

import pytest
from fastapi.testclient import TestClient

TEST_DB = os.environ.get("TEST_DATABASE_URL")
KEYS = {
    "API_KEY__MAIN_ACO__ADMIN": "main-admin",
    "API_KEY__MAIN_ACO__CARE_MANAGER": "main-care",
    "API_KEY__MAIN_ACO__AGENT": "main-agent",
    "API_KEY__OTHER_ACO__ADMIN": "other-admin",
    "API_KEY__OTHER_ACO__CARE_MANAGER": "other-care",
}


def auth(key):
    return {"Authorization": f"Bearer {key}"}


def member(member_id="T-001", **changes):
    """An invented member. No row from the real exports appears in this repo."""
    return {
        "member_id": member_id, "first_name": "Robert", "last_name": "Testerson", "sex": "M",
        "birth_year": 1960, "preferred_language": "en", "phone": "(500) 555-0100",
        "care_manager": "Able A.", "risk_tier": 2, "open_gaps": ["COL-E"], "last_contact_at": None,
        "last_contact_outcome": None, "outreach_consent": "granted", "deceased_date": None,
    } | changes


def page(*rows, snapshot="2026-12-14"):
    return {"snapshot_date": snapshot, "page": 1, "data": list(rows)}


@pytest.fixture
def client(monkeypatch):
    """The real app on a real, empty database. Tests run the worker by hand."""
    if not TEST_DB:
        pytest.skip("TEST_DATABASE_URL is not set")
    from app import db, worker
    from app.main import app

    monkeypatch.setenv("DATABASE_URL", TEST_DB)
    monkeypatch.setenv("AS_OF_DATE", "2026-12-20")
    for name, value in KEYS.items():
        monkeypatch.setenv(name, value)
    db.close()
    with db.system_tx() as conn:
        conn.execute("DROP SCHEMA IF EXISTS mdm CASCADE")
    db.migrate()
    monkeypatch.setattr(worker, "run_forever", lambda stop: None)
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c
    db.close()


@pytest.fixture
def send(client):
    """Uploads a file, runs the queue dry and returns the finished job."""
    from app import worker

    def _send(payload, kind="members", key="main-admin", **headers):
        r = client.post(f"/v1/ingest/{kind}", json=payload, headers=auth(key) | headers)
        assert r.status_code == 202, r.text
        while worker.run_one():
            pass
        job = client.get(f"/v1/jobs/{r.json()['job_id']}", headers=auth(key)).json()
        return job | {"duplicate": r.json()["duplicate"]}

    return _send
