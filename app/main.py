import logging
import time
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app import config
from app.db import SessionLocal
from app.ingest import apply_latest_outcome, ingest_claims, ingest_members, ingest_members_v2
from app.logs import setup_logging
from app.models import Claim, IngestRun, Member, Outcome, Quarantine, RawRecord
from app.normalize import as_utc
from app.worklist import build_worklist, do_not_contact_reason, flags, worklist_gaps

log = logging.getLogger("api")


def run_ingest(tenant_id: str) -> list[IngestRun]:
    with SessionLocal() as session:
        runs = [ingest_members(session, tenant_id)]
        if config.ACCEPT_V2:
            runs.append(ingest_members_v2(session, tenant_id))
        return runs + [ingest_claims(session, tenant_id)]


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()  # tables are created by `alembic upgrade head` before the app starts
    if config.SEED_TENANT:
        try:
            run_ingest(config.SEED_TENANT)  # idempotent: safe on every boot
        except Exception:
            log.exception("seed_ingest_failed", extra={"fields": {"tenant_id": config.SEED_TENANT}})
    yield


app = FastAPI(title="Palmetto golden-record service", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def access_log(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    route = request.scope.get("route")
    log.info("request", extra={"fields": {
        "method": request.method,
        "route": getattr(route, "path", "unmatched"),  # template, never the raw path (it holds member keys)
        "status": response.status_code,
        "duration_ms": round((time.perf_counter() - start) * 1000, 1),
    }})
    return response


def get_session():
    with SessionLocal() as session:
        yield session


def get_tenant(x_api_key: Annotated[str | None, Header()] = None) -> str:
    tenant = config.API_KEYS.get(x_api_key or "")
    if tenant is None:
        raise HTTPException(401, "missing or invalid X-API-Key")
    return tenant


DB = Annotated[Session, Depends(get_session)]
Tenant = Annotated[str, Depends(get_tenant)]


def iso(dt) -> str | None:
    return as_utc(dt).isoformat() if dt else None


def member_out(m: Member) -> dict:
    return {
        "member_key": m.member_key,
        "first_name": m.first_name,
        "last_name": m.last_name,
        "sex": m.sex,
        "birth_year": m.birth_year,
        "preferred_language": m.preferred_language,
        "phone": m.phone,
        "phone_valid": m.phone_valid,
        "care_manager": m.care_manager,
        "risk_score": m.risk_score,
        "open_gaps": m.open_gaps,
        "last_contact_at": iso(m.last_contact_at),
        "last_contact_outcome": m.last_contact_outcome,
        "outreach_opt_out": m.opt_out_status,
        "deceased_date": m.deceased_date.isoformat() if m.deceased_date else None,
        "do_not_contact_reason": do_not_contact_reason(m),
        "flags": flags(m),
        "lineage": {"winning_source": m.winning_source, "event_at": iso(m.event_at), "updated_at": iso(m.updated_at)},
    }


def load_member(db: Session, tenant: str, member_key: str) -> Member:
    member = db.get(Member, (tenant, member_key.strip().upper()))
    if member is None:  # also what another tenant's key looks like: no existence leak
        raise HTTPException(404, "member not found")
    return member


# ---------- health ----------

@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready(db: DB):
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        raise HTTPException(503, "database unavailable")
    return {"status": "ready"}


# ---------- members ----------

@app.get("/members/{member_key}")
def get_member(member_key: str, db: DB, tenant: Tenant):
    m = load_member(db, tenant, member_key)
    claims = db.scalars(select(Claim).where(Claim.tenant_id == tenant, Claim.member_key == m.member_key)).all()
    source_rows = db.scalar(select(func.count()).select_from(RawRecord).where(
        RawRecord.tenant_id == tenant, RawRecord.member_key == m.member_key))
    return {
        **member_out(m),
        "source_record_count": source_rows,
        # Context only: claims never close a source gap flag (see README).
        "recent_claims": [{"code": c.code, "service_date": c.service_date, "received_date": c.received_date}
                          for c in claims],
    }


GAP_COLUMNS = {"CBP": Member.gap_cbp, "EED": Member.gap_eed}


@app.get("/members")
def search_members(db: DB, tenant: Tenant,
                   care_manager: str | None = None,
                   gap: Literal["CBP", "EED"] | None = None,
                   limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
    stmt = select(Member).where(Member.tenant_id == tenant)
    if care_manager:
        stmt = stmt.where(Member.care_manager == care_manager)
    if gap:
        stmt = stmt.where(GAP_COLUMNS[gap].is_(True))
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = db.scalars(stmt.order_by(Member.member_key).limit(limit).offset(offset)).all()
    return {"total": total, "limit": limit, "offset": offset, "items": [member_out(m) for m in rows]}


@app.get("/worklist")
def worklist(db: DB, tenant: Tenant, care_manager: str):
    members = db.scalars(select(Member).where(
        Member.tenant_id == tenant, Member.care_manager == care_manager,
        Member.gap_cbp.is_(True) | Member.gap_eed.is_(True))).all()
    ranked, excluded = build_worklist(members)
    return {
        "care_manager": care_manager,
        "measures": ["CBP", "EED"],
        "priority_rule": "both gaps first, then higher risk_score, then never/longest-ago contacted",
        "count": len(ranked),
        "items": [{
            "rank": i,
            "member_key": m.member_key,
            "name": f"{m.first_name} {m.last_name}",
            "phone": m.phone,
            "preferred_language": m.preferred_language,
            "open_gaps": worklist_gaps(m),
            "risk_score": m.risk_score,
            "last_contact_at": iso(m.last_contact_at),
            "last_contact_outcome": m.last_contact_outcome,
            "flags": flags(m),
        } for i, m in enumerate(ranked, start=1)],
        "excluded": [{"member_key": m.member_key, "reason": reason} for m, reason in excluded],
    }


# ---------- outcomes ----------

class OutcomeIn(BaseModel):
    outcome: Literal["reached", "voicemail", "no_answer", "wrong_number", "declined", "opted_out"]
    contacted_at: datetime | None = Field(None, description="ISO-8601 with offset; defaults to now")
    note: str | None = Field(None, max_length=500)


@app.post("/members/{member_key}/outcomes", status_code=201)
def record_outcome(member_key: str, body: OutcomeIn, db: DB, tenant: Tenant):
    m = load_member(db, tenant, member_key)
    now = datetime.now(timezone.utc)
    contacted_at = body.contacted_at or now
    if contacted_at.tzinfo is None:
        raise HTTPException(422, "contacted_at must include a UTC offset")
    contacted_at = contacted_at.astimezone(timezone.utc)
    if contacted_at > now:
        raise HTTPException(422, "contacted_at is in the future")

    outcome = Outcome(tenant_id=tenant, member_key=m.member_key, outcome=body.outcome,
                      contacted_at=contacted_at, note=body.note)
    db.add(outcome)
    db.flush()
    apply_latest_outcome(db, m)
    if body.outcome == "opted_out":
        m.opted_out_via_outreach = True  # sticky: a later source row cannot re-open contact
    db.commit()
    log.info("outcome_recorded", extra={"fields": {"tenant_id": tenant, "outcome": body.outcome}})
    return {"id": outcome.id, "member_key": m.member_key, "outcome": outcome.outcome,
            "contacted_at": iso(outcome.contacted_at), "member": member_out(m)}


# ---------- admin ----------

@app.post("/admin/ingest")
def trigger_ingest(tenant: Tenant):
    if tenant != config.SEED_TENANT:  # the export files belong to one tenant; never load them into another
        raise HTTPException(403, "no export is configured for this tenant")
    return [{"run_id": r.id, "feed": r.feed, "status": r.status} for r in run_ingest(tenant)]


@app.get("/admin/status")
def admin_status(db: DB, tenant: Tenant):
    def count(model, *where):
        return db.scalar(select(func.count()).select_from(model).where(model.tenant_id == tenant, *where))

    members = db.scalars(select(Member).where(Member.tenant_id == tenant)).all()
    _, excluded = build_worklist(members)
    runs = db.scalars(select(IngestRun).where(IngestRun.tenant_id == tenant)
                      .order_by(IngestRun.id.desc()).limit(20)).all()
    by_reason = db.execute(select(Quarantine.reason, func.count()).where(Quarantine.tenant_id == tenant)
                           .group_by(Quarantine.reason)).all()
    return {
        "tenant_id": tenant,
        "counts": {
            "golden_members": len(members),
            "raw_source_records": count(RawRecord),
            "rejected_rows": count(Quarantine),
            "claims": count(Claim),
            "outcomes": count(Outcome),
            "members_with_open_cbp_or_eed": sum(1 for m in members if worklist_gaps(m)),
            "excluded_from_worklist": len(excluded),
            "members_without_care_manager": sum(1 for m in members if not m.care_manager),
        },
        "name_mismatches_for_review": sorted(m.member_key for m in members if m.name_mismatch),
        "rejected_by_reason": dict(by_reason),
        "excluded_by_reason": Counter(reason for _, reason in excluded),
        "ingest_runs": [{
            "id": r.id, "feed": r.feed, "status": r.status, "started_at": iso(r.started_at),
            "finished_at": iso(r.finished_at), "pages": r.pages, "rows_seen": r.rows_seen,
            "rows_new": r.rows_new, "rows_duplicate": r.rows_duplicate, "golden_changed": r.golden_changed,
            "golden_kept": r.golden_kept, "quarantined": r.quarantined, "error": r.error,
        } for r in runs],
    }


@app.get("/admin/rejected")
def rejected_rows(db: DB, tenant: Tenant, limit: int = Query(100, ge=1, le=1000)):
    rows = db.scalars(select(Quarantine).where(Quarantine.tenant_id == tenant)
                      .order_by(Quarantine.id.desc()).limit(limit)).all()
    return [{"id": q.id, "source": q.source, "member_key": q.member_key, "reason": q.reason, "detail": q.detail,
             "ingest_run_id": q.ingest_run_id, "received_at": iso(q.received_at), "payload": q.payload}
            for q in rows]
