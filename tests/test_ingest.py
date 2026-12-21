import json
from datetime import datetime, timezone

from sqlalchemy import func, select

from app.ingest import ingest_claims, ingest_members
from app.models import Claim, Member, Quarantine, RawRecord

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def snapshot(session):
    """Everything that must not change when the same pages are loaded again."""
    members = session.scalars(select(Member).order_by(Member.member_key)).all()
    return {
        "members": [(m.member_key, m.winning_hash, m.last_contact_at, m.opt_out_status) for m in members],
        "raw": session.scalar(select(func.count()).select_from(RawRecord)),
        "quarantine": session.scalar(select(func.count()).select_from(Quarantine)),
        "claims": session.scalar(select(func.count()).select_from(Claim)),
    }


def write_pages(tmp_path, *pages, snapshots=None):
    for i, rows in enumerate(pages, start=1):
        nxt = f"/v1/members?page={i + 1}" if i < len(pages) else None
        snapshot = snapshots[i - 1] if snapshots else "2026-12-11"
        (tmp_path / f"members_page_{i}.json").write_text(json.dumps(
            {"snapshot_date": snapshot, "page": i, "next_page": nxt, "data": rows}))
    return tmp_path


def member_row(key="SYN-M-000001", contact="2026-10-01T10:00:00Z", **over):
    return {"member_key": key, "care_manager": "Brooks T.", "risk_score": 1.0, "open_gaps": ["CBP"],
            "last_contact_at": contact, "outreach_opt_out": "N", "deceased_date": None, **over}


def test_real_export_counts(session):
    run = ingest_members(session, "palmetto", now=NOW)
    assert (run.status, run.pages, run.rows_seen) == ("succeeded", 3, 112)
    assert run.quarantined == 2  # the two rows dated 2026-12-20, after the 2026-12-11 snapshot
    assert {q.reason for q in session.scalars(select(Quarantine))} == {"future_dated"}
    assert session.scalar(select(func.count()).select_from(Member)) == 110


def test_ingest_twice_is_a_no_op(session):
    ingest_members(session, "palmetto", now=NOW)
    ingest_claims(session, "palmetto")
    before = snapshot(session)

    members_again = ingest_members(session, "palmetto", now=NOW)
    claims_again = ingest_claims(session, "palmetto")

    assert snapshot(session) == before
    assert (members_again.rows_new, members_again.rows_duplicate, members_again.golden_changed) == (0, 112, 0)
    assert members_again.quarantined == 0  # already-quarantined rows are not re-counted
    assert (claims_again.rows_new, claims_again.rows_duplicate) == (0, 4)


def test_duplicate_row_inside_one_load_counts_once(session, tmp_path):
    row = member_row()
    run = ingest_members(session, "t", write_pages(tmp_path, [row, row]), now=NOW)
    assert (run.rows_new, run.rows_duplicate) == (1, 1)


def test_newest_event_wins_even_when_it_arrives_first(session, tmp_path):
    newer = member_row(contact="2026-11-01T10:00:00Z", risk_score=3.0)
    older = member_row(contact="2026-09-01T10:00:00Z", risk_score=1.0)
    run = ingest_members(session, "t", write_pages(tmp_path, [newer], [older]), now=NOW)
    member = session.get(Member, ("t", "SYN-M-000001"))
    assert member.risk_score == 3.0
    assert (run.golden_changed, run.golden_kept) == (1, 1)
    assert session.scalar(select(func.count()).select_from(RawRecord)) == 2  # loser kept for audit


def test_merge_result_does_not_depend_on_arrival_order(session, tmp_path):
    a = member_row(contact="2026-10-01T17:00:00-06:00", risk_score=2.0)  # 23:00Z: newest
    b = member_row(contact="2026-10-01T20:00:00Z", risk_score=1.0)
    ingest_members(session, "t1", write_pages(tmp_path, [a, b]), now=NOW)
    ingest_members(session, "t2", write_pages(tmp_path, [b, a]), now=NOW)
    assert session.get(Member, ("t1", "SYN-M-000001")).risk_score == 2.0
    assert session.get(Member, ("t2", "SYN-M-000001")).risk_score == 2.0


def test_bad_rows_are_quarantined_not_merged(session, tmp_path):
    rows = [member_row(key=None), member_row(key="BAD-1"), member_row(contact="2026-10-01T10:00:00")]
    run = ingest_members(session, "t", write_pages(tmp_path, rows), now=NOW)
    reasons = sorted(q.reason for q in session.scalars(select(Quarantine)))
    assert reasons == ["bad_timestamp", "malformed_key", "missing_key"]
    assert run.quarantined == 3 and session.scalar(select(func.count()).select_from(Member)) == 0


def test_same_key_in_two_tenants_stays_separate(session, tmp_path):
    pages = write_pages(tmp_path, [member_row()])
    ingest_members(session, "t1", pages, now=NOW)
    run = ingest_members(session, "t2", pages, now=NOW)
    assert run.rows_new == 1  # not a duplicate of tenant t1's row
    assert session.scalar(select(func.count()).select_from(Member)) == 2


def test_reported_death_is_never_undone_by_a_newer_row(session, tmp_path):
    died = member_row(contact="2026-09-01T10:00:00Z", deceased_date="2026-11-16")
    newer = member_row(contact="2026-11-01T10:00:00Z", deceased_date=None)
    ingest_members(session, "t1", write_pages(tmp_path, [died, newer]), now=NOW)
    ingest_members(session, "t2", write_pages(tmp_path, [newer, died]), now=NOW)
    for tenant in ("t1", "t2"):
        member = session.get(Member, (tenant, "SYN-M-000001"))
        assert str(member.deceased_date) == "2026-11-16"
        assert member.last_contact_at.strftime("%m-%d") == "11-01"  # other fields still follow the newest row


def test_newer_export_wins_but_a_blank_last_contact_never_erases_a_real_one(session, tmp_path):
    called = member_row(contact="2026-09-06T20:00:00Z", risk_score=1.0, last_contact_outcome="reached")
    newer_blank = member_row(contact=None, risk_score=4.0, last_contact_outcome=None)
    for tenant, order in (("t1", [[called], [newer_blank]]), ("t2", [[newer_blank], [called]])):
        snapshots = ["2026-12-11", "2026-12-15"] if tenant == "t1" else ["2026-12-15", "2026-12-11"]
        ingest_members(session, tenant, write_pages(tmp_path, *order, snapshots=snapshots), now=NOW)
        member = session.get(Member, (tenant, "SYN-M-000001"))
        assert member.risk_score == 4.0  # the newer export wins
        assert member.last_contact_at.strftime("%m-%d") == "09-06" and member.last_contact_outcome == "reached"
