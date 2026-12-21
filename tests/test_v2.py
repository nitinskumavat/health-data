"""Atlasyn v2 records arriving alongside v1, using the real overlap sample in data/."""
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.ingest import ingest_claims, ingest_members, ingest_members_v2
from app.main import app
from app.models import Member, RawRecord
from app.normalize import Rejected, normalize_member

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def v2(**over):
    base = {"schema_version": "2", "member_id": "SYN-M-000001", "name": {"given": "A", "family": "B"},
            "contact": {"phone": "+19735550142", "language": "en"}, "assignment": {"care_manager": "Dube N."},
            "risk": {"score": 2.0}, "gaps": [{"measure": "CBP", "status": "open"}],
            "last_contact": {"at": "2026-11-02T15:10:00Z", "outcome": "no_answer"},
            "consent": {"outreach": {"status": "granted"}}, "vital_status": {"deceased_on": None},
            "source_updated_at": "2026-12-14T09:00:00Z"}
    return {**base, **over}


def fields(row):
    return normalize_member(row, "atlasyn", None, NOW).fields


@pytest.mark.parametrize("consent,expected", [("granted", "not_opted_out"), ("revoked", "opted_out"),
                                              ("unknown", "unknown"), ("something_new", "unknown")])
def test_v2_consent_polarity(consent, expected):
    assert fields(v2(consent={"outreach": {"status": consent}}))["opt_out_status"] == expected


def test_v2_closed_gaps_do_not_count():
    f = fields(v2(gaps=[{"measure": "CBP", "status": "closed"}, {"measure": "EED", "status": "open"}]))
    assert f["open_gaps"] == ["EED"] and not f["gap_cbp"] and f["gap_eed"]


def test_v2_field_mapping():
    rec = normalize_member(v2(last_contact={"at": "2026-10-20T14:00:00Z", "outcome": "left_voicemail"}),
                           "atlasyn", None, NOW)
    assert rec.member_key == "SYN-M-000001" and rec.schema_version == "2"
    assert rec.as_of == datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)
    assert rec.fields["last_contact_outcome"] == "voicemail"
    assert rec.fields["phone_valid"] is True  # E.164
    assert fields(v2(contact={"phone": None}))["phone_valid"] is False


def ingest_all(session, tenant, v2_first=False):
    steps = [ingest_members_v2, ingest_members] if v2_first else [ingest_members, ingest_members_v2]
    for step in steps:
        step(session, tenant, now=NOW)


def snapshot(session, tenant):
    rows = session.scalars(select(Member).where(Member.tenant_id == tenant).order_by(Member.member_key)).all()
    return [(m.member_key, m.first_name, m.opt_out_status, m.open_gaps, m.last_contact_at, m.last_contact_outcome,
             m.deceased_date, m.care_manager, m.name_mismatch) for m in rows]


def test_overlap_sample_merges_as_agreed(session):
    ingest_all(session, "t")
    get = lambda key: session.get(Member, ("t", key))  # noqa: E731
    assert session.scalar(select(func.count()).select_from(Member)) == 112

    m = get("SYN-M-040229")  # v2 newer: consent revoked
    assert (m.first_name, m.opt_out_status, m.schema_version) == ("Tomas", "opted_out", "2")

    m = get("SYN-M-972205")  # v2 newer: CBP closed, new outcome spelling
    assert m.open_gaps == ["EED"] and m.last_contact_outcome == "voicemail"

    m = get("SYN-M-204222")  # v2 updated before the v1 export date: v1 stays, earliest death kept
    assert m.first_name == "Michael" and m.deceased_date == date(2026, 9, 30)
    assert m.last_contact_outcome == "reached"

    m = get("SYN-M-676397")  # v1 row was future-dated; v2 creates the member
    assert (m.care_manager, m.schema_version) == ("Gomez L.", "2")

    assert get("SYN-M-990017").care_manager is None  # new in v2, no care manager


def test_v1_v2_merge_is_order_independent_and_idempotent(session):
    ingest_all(session, "a")
    ingest_all(session, "b", v2_first=True)
    assert snapshot(session, "a") == snapshot(session, "b")

    before, raw_before = snapshot(session, "a"), session.scalar(select(func.count()).select_from(RawRecord))
    ingest_all(session, "a")
    assert snapshot(session, "a") == before
    assert session.scalar(select(func.count()).select_from(RawRecord)) == raw_before


def test_accept_v2_switch_off_ignores_v2(monkeypatch):
    monkeypatch.setattr("app.config.SEED_TENANT", "tenant_a")
    monkeypatch.setattr("app.config.ACCEPT_V2", False)
    with TestClient(app) as client:
        status = client.get("/admin/status", headers={"X-API-Key": "key-a"}).json()
    assert status["counts"]["golden_members"] == 110
    assert "members_v2" not in {r["feed"] for r in status["ingest_runs"]}


def test_worklist_after_v2(session):
    ingest_all(session, "tenant_a")
    ingest_claims(session, "tenant_a")
    with TestClient(app) as client:
        dube = client.get("/worklist", params={"care_manager": "Dube N."}, headers={"X-API-Key": "key-a"}).json()
        gomez = client.get("/worklist", params={"care_manager": "Gomez L."}, headers={"X-API-Key": "key-a"}).json()
    assert {e["member_key"]: e["reason"] for e in dube["excluded"]}["SYN-M-040229"] == "opted_out"
    assert "SYN-M-676397" in {i["member_key"] for i in gomez["items"]}


def test_name_mismatches_and_missing_care_manager_are_reported(session):
    ingest_all(session, "tenant_a")
    with TestClient(app) as client:
        status = client.get("/admin/status", headers={"X-API-Key": "key-a"}).json()
    assert status["name_mismatches_for_review"] == ["SYN-M-040229", "SYN-M-204222", "SYN-M-972205"]
    assert status["counts"]["members_without_care_manager"] == 1  # SYN-M-990017


def test_v2_row_leaves_fields_it_does_not_carry():
    rec = normalize_member(v2(), "atlasyn", None, NOW)
    assert "sex" not in rec.fields and "birth_year" not in rec.fields
    assert rec.fields["opt_out_raw"] == "granted"  # stored as Atlasyn sent it


def test_v2_sex_and_birth_year_survive_a_newer_v2_row(session):
    ingest_all(session, "t")
    m = session.get(Member, ("t", "SYN-M-040229"))  # v2 won for this member
    assert (m.sex, m.birth_year) == ("M", 1957)


def test_v2_row_without_source_updated_at_is_set_aside():
    with pytest.raises(Rejected) as rej:
        normalize_member(v2(source_updated_at=None), "atlasyn", None, NOW)
    assert rej.value.reason == "missing_as_of"
