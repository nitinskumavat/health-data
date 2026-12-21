import json
import logging

import pytest
from fastapi.testclient import TestClient

from app.db import SessionLocal
from app.ingest import ingest_claims, ingest_members
from app.logs import JsonFormatter
from app.main import app

A = {"X-API-Key": "key-a"}
B = {"X-API-Key": "key-b"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr("app.config.SEED_TENANT", "tenant_a")  # the export belongs to tenant A
    with SessionLocal() as s:
        ingest_members(s, "tenant_a")
        ingest_claims(s, "tenant_a")
    with TestClient(app) as c:
        yield c


def test_health_and_ready(client):
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/ready").json() == {"status": "ready"}


def test_requires_api_key(client):
    assert client.get("/members/SYN-M-914071").status_code == 401


def test_member_lookup(client):
    body = client.get("/members/syn-m-914071", headers=A).json()
    assert body["member_key"] == "SYN-M-914071"
    assert body["last_contact_at"] == "2026-08-24T18:48:00+00:00"


def test_offset_timestamp_returned_in_utc(client):
    body = client.get("/members/SYN-M-526229", headers=A).json()  # source: 2026-09-14T16:55:00-06:00
    assert body["last_contact_at"] == "2026-09-14T22:55:00+00:00"


def test_claims_are_context_only(client):
    body = client.get("/members/SYN-M-876055", headers=A).json()
    assert [c["code"] for c in body["recent_claims"]] == ["AWV"]
    assert body["open_gaps"] == ["CBP", "EED"]  # source flags untouched


def test_other_tenant_cannot_read_records(client):
    assert client.get("/members/SYN-M-914071", headers=B).status_code == 404
    assert client.get("/members", headers=B).json()["total"] == 0
    assert client.get("/worklist", params={"care_manager": "Brooks T."}, headers=B).json()["items"] == []
    assert client.post("/members/SYN-M-914071/outcomes", json={"outcome": "reached"}, headers=B).status_code == 404


def test_search_by_care_manager_and_gap(client):
    body = client.get("/members", params={"care_manager": "Engström K.", "gap": "EED"}, headers=A).json()
    assert body["total"] > 0
    assert all(m["care_manager"] == "Engström K." and "EED" in m["open_gaps"] for m in body["items"])


def test_worklist_excludes_do_not_contact(client):
    body = client.get("/worklist", params={"care_manager": "Dube N."}, headers=A).json()
    listed = {i["member_key"] for i in body["items"]}
    excluded = {e["member_key"]: e["reason"] for e in body["excluded"]}
    assert excluded["SYN-M-044308"] == "deceased"
    assert "SYN-M-044308" not in listed
    assert [i["rank"] for i in body["items"]] == list(range(1, len(listed) + 1))


def test_outcome_updates_golden_record_and_survives_reingest(client):
    key = "SYN-M-914071"  # source last contact 2026-08-24
    resp = client.post(f"/members/{key}/outcomes", headers=A,
                       json={"outcome": "reached", "contacted_at": "2026-12-15T09:00:00-05:00"})
    assert resp.status_code == 201
    assert resp.json()["member"]["last_contact_at"] == "2026-12-15T14:00:00+00:00"

    client.post("/admin/ingest", headers=A)  # re-ingest must not roll the contact back
    body = client.get(f"/members/{key}", headers=A).json()
    assert (body["last_contact_at"], body["last_contact_outcome"]) == ("2026-12-15T14:00:00+00:00", "reached")


def test_opted_out_outcome_removes_member_from_worklist(client):
    key = "SYN-M-914071"
    client.post(f"/members/{key}/outcomes", headers=A, json={"outcome": "opted_out"})
    body = client.get("/worklist", params={"care_manager": "Brooks T."}, headers=A).json()
    assert key not in {i["member_key"] for i in body["items"]}
    assert {e["member_key"]: e["reason"] for e in body["excluded"]}[key] == "opted_out"


def test_outcome_validation(client):
    url = "/members/SYN-M-914071/outcomes"
    assert client.post(url, headers=A, json={"outcome": "teleported"}).status_code == 422
    assert client.post(url, headers=A, json={"outcome": "reached",
                                             "contacted_at": "2099-01-01T00:00:00Z"}).status_code == 422


def test_admin_status(client):
    body = client.get("/admin/status", headers=A).json()
    assert body["counts"]["golden_members"] == 112  # 110 from v1, plus 676397 and 990017 from v2
    assert body["counts"]["rejected_rows"] == 2
    assert body["rejected_by_reason"] == {"future_dated": 2}
    assert {r["feed"] for r in body["ingest_runs"]} == {"members", "members_v2", "claims"}
    assert len(client.get("/admin/rejected", headers=A).json()) == 2


def test_logs_contain_no_member_data(client, caplog):
    caplog.set_level(logging.INFO)
    client.post("/members/SYN-M-914071/outcomes", headers=A, json={"outcome": "reached", "note": "spoke to Gloria"})
    client.get("/members/SYN-M-914071", headers=A)
    client.post("/admin/ingest", headers=A)
    lines = [JsonFormatter().format(r) for r in caplog.records if r.name in ("api", "ingest")]
    assert {"request", "outcome_recorded", "ingest_finished"} <= {json.loads(line)["event"] for line in lines}
    text = "\n".join(lines)
    assert "SYN-M-914071" not in text and "Gloria" not in text and "555-0185" not in text


def test_other_tenant_cannot_load_the_export(client):
    assert client.post("/admin/ingest", headers=B).status_code == 403
    assert client.get("/members", headers=B).json()["total"] == 0
    assert client.post("/admin/ingest", headers=A).status_code == 200
