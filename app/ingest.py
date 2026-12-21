"""Ingest member and claim export pages for one tenant. Idempotent: re-running is a no-op."""
import json
import logging
import re
from datetime import date, datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import config
from app.models import Claim, IngestRun, Member, Outcome, Quarantine, RawRecord
from app.normalize import Rejected, as_utc, content_hash, merge_rank, normalize_member, parse_date

log = logging.getLogger("ingest")


def apply_latest_outcome(session: Session, member: Member) -> None:
    """Contact fields follow the newest event, whether it came from a source row or from our outcomes."""
    latest = session.scalars(
        select(Outcome).where(Outcome.tenant_id == member.tenant_id, Outcome.member_key == member.member_key)
        .order_by(Outcome.contacted_at.desc(), Outcome.id.desc()).limit(1)
    ).first()
    if latest is not None:
        _keep_latest_contact(member, latest.contacted_at, latest.outcome)


def _keep_latest_contact(member: Member, at: datetime | None, outcome: str | None) -> None:
    """Last contact never moves backwards or to blank, whichever row or outcome it came from."""
    at = as_utc(at)
    if at is not None and (member.last_contact_at is None or at > as_utc(member.last_contact_at)):
        member.last_contact_at, member.last_contact_outcome = at, outcome


def _names_differ(member: Member, fields: dict) -> bool:
    def name(first, last):
        return " ".join(filter(None, [first, last])).casefold().strip()
    ours, theirs = name(member.first_name, member.last_name), name(fields["first_name"], fields["last_name"])
    return bool(ours and theirs and ours != theirs)


def _keep_death(member: Member, reported: date | None) -> None:
    """A reported death is never undone by another row; the earliest date wins so load order doesn't matter."""
    if reported is not None and (member.deceased_date is None or reported < member.deceased_date):
        member.deceased_date = reported


def _page_file(data_dir: Path, next_page: str | None) -> Path | None:
    """Map the API's `next_page` link (/v1/members?page=2) to its export file."""
    match = re.search(r"page=(\d+)", next_page or "")
    return data_dir / f"members_page_{match.group(1)}.json" if match else None


def _already_seen(session: Session, tenant_id: str, digest: str) -> bool:
    return any(
        session.scalar(select(model.id).where(model.tenant_id == tenant_id, model.content_hash == digest))
        for model in (RawRecord, Quarantine, Claim)
    )


def _quarantine(session: Session, run: IngestRun, row: dict, digest: str, source: str, rej: Rejected) -> None:
    key = row.get("member_key")
    session.add(Quarantine(
        tenant_id=run.tenant_id, source=source, member_key=key[:64] if isinstance(key, str) else None,
        reason=rej.reason, detail=rej.detail, content_hash=digest, payload=row, ingest_run_id=run.id,
    ))
    run.quarantined += 1


def _merge_member_row(session: Session, run: IngestRun, row: dict, snapshot: date | None, now: datetime) -> None:
    tenant_id, digest = run.tenant_id, content_hash(row)
    if _already_seen(session, tenant_id, digest):
        run.rows_duplicate += 1
        return
    try:
        rec = normalize_member(row, config.DEFAULT_SOURCE, snapshot, now)
    except Rejected as rej:
        _quarantine(session, run, row, digest, str(row.get("source") or config.DEFAULT_SOURCE), rej)
        return

    session.add(RawRecord(tenant_id=tenant_id, source=rec.source, member_key=rec.member_key, content_hash=digest,
                          event_at=rec.event_at, as_of=rec.as_of, schema_version=rec.schema_version,
                          payload=row, ingest_run_id=run.id))
    run.rows_new += 1

    member = session.get(Member, (tenant_id, rec.member_key), with_for_update=True)
    if member is not None and _names_differ(member, rec.fields):
        member.name_mismatch = True  # merged by key as agreed; listed in /admin/status for review
    if member is None:
        member = Member(tenant_id=tenant_id, member_key=rec.member_key)
        session.add(member)
    elif merge_rank(rec.as_of, rec.event_at, digest) < merge_rank(
            as_utc(member.as_of), as_utc(member.event_at), member.winning_hash):
        _keep_death(member, rec.fields["deceased_date"])
        _keep_latest_contact(member, rec.event_at, rec.fields["last_contact_outcome"])
        run.golden_kept += 1  # older row: kept in raw_records; only death and last contact can carry over
        return
    reported_death, prior_contact = member.deceased_date, (member.last_contact_at, member.last_contact_outcome)
    for name, value in rec.fields.items():
        setattr(member, name, value)
    _keep_death(member, reported_death)
    _keep_latest_contact(member, *prior_contact)
    member.event_at, member.as_of, member.schema_version = rec.event_at, rec.as_of, rec.schema_version
    member.winning_source, member.winning_hash = rec.source, digest
    apply_latest_outcome(session, member)  # an outcome we recorded may be newer than the source's
    run.golden_changed += 1


def _add_claim_row(session: Session, run: IngestRun, row: dict) -> None:
    digest = content_hash(row)
    if _already_seen(session, run.tenant_id, digest):
        run.rows_duplicate += 1
        return
    try:
        service_date = parse_date(row.get("service_date"), "service_date")
        received_date = parse_date(row.get("received_date"), "received_date")
    except Rejected as rej:
        _quarantine(session, run, row, digest, "claims", rej)
        return
    key = str(row.get("member_key") or "").strip().upper()
    session.add(Claim(tenant_id=run.tenant_id, member_key=key, code=row.get("code"), content_hash=digest,
                      service_date=service_date, received_date=received_date, note=row.get("note")))
    run.rows_new += 1


def _run(session: Session, tenant_id: str, feed: str, pages) -> IngestRun:
    """Process an iterable of (page_dict, row_handler) with one commit per page, and record the run."""
    run = IngestRun(tenant_id=tenant_id, feed=feed)
    session.add(run)
    session.commit()
    try:
        for rows, handle in pages(run):
            for row in rows:
                run.rows_seen += 1
                handle(row)
                session.flush()  # later rows in the page must see this one
            run.pages += 1
            session.commit()  # a crash loses at most one page; re-running is safe
        run.status = "succeeded"
    except Exception as exc:
        session.rollback()
        run.status, run.error = "failed", type(exc).__name__
        raise
    finally:
        run.finished_at = datetime.now(timezone.utc)
        session.commit()
        log.info("ingest_finished", extra={"fields": {
            "tenant_id": tenant_id, "run_id": run.id, "feed": feed, "status": run.status, "pages": run.pages,
            "rows_seen": run.rows_seen, "rows_new": run.rows_new, "rows_duplicate": run.rows_duplicate,
            "golden_changed": run.golden_changed, "golden_kept": run.golden_kept, "quarantined": run.quarantined,
        }})
    return run


def ingest_members(session: Session, tenant_id: str, data_dir: Path = config.DATA_DIR,
                   now: datetime | None = None) -> IngestRun:
    now = now or datetime.now(timezone.utc)

    def pages(run: IngestRun):
        path, visited = data_dir / "members_page_1.json", set()
        while path is not None and path not in visited:
            visited.add(path)
            page = json.loads(path.read_text())
            snapshot = parse_date(page.get("snapshot_date"), "snapshot_date")
            yield page.get("data", []), lambda row: _merge_member_row(session, run, row, snapshot, now)
            path = _page_file(data_dir, page.get("next_page"))

    return _run(session, tenant_id, "members", pages)


def ingest_members_v2(session: Session, tenant_id: str, data_dir: Path = config.DATA_DIR,
                      now: datetime | None = None) -> IngestRun:
    """Atlasyn v2 export: members_v2_page_N.json with `records` and `total_pages`, no snapshot date."""
    now = now or datetime.now(timezone.utc)

    def pages(run: IngestRun):
        number, total = 1, 1
        while number <= total and (path := data_dir / f"members_v2_page_{number}.json").exists():
            page = json.loads(path.read_text())
            total = int(page.get("total_pages") or 1)
            yield page.get("records", []), lambda row: _merge_member_row(session, run, row, None, now)
            number += 1

    return _run(session, tenant_id, "members_v2", pages)


def ingest_claims(session: Session, tenant_id: str, data_dir: Path = config.DATA_DIR) -> IngestRun:
    def pages(run: IngestRun):
        page = json.loads((data_dir / "recent_claims.json").read_text())
        yield page.get("data", []), lambda row: _add_claim_row(session, run, row)

    return _run(session, tenant_id, "claims", pages)
