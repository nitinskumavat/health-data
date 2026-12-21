"""Schema. Every table carries tenant_id and every query filters on it."""
from datetime import date, datetime, timezone

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql.expression import false as sa_false

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class IngestRun(Base):
    __tablename__ = "ingest_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    feed: Mapped[str] = mapped_column(String(64))  # members | claims
    status: Mapped[str] = mapped_column(String(16), default="running")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pages: Mapped[int] = mapped_column(Integer, default=0)
    rows_seen: Mapped[int] = mapped_column(Integer, default=0)
    rows_new: Mapped[int] = mapped_column(Integer, default=0)  # first time this exact row was seen
    rows_duplicate: Mapped[int] = mapped_column(Integer, default=0)  # already ingested: no-op
    golden_changed: Mapped[int] = mapped_column(Integer, default=0)  # golden record created/replaced
    golden_kept: Mapped[int] = mapped_column(Integer, default=0)  # older version lost the merge
    quarantined: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String(500))


class RawRecord(Base):
    """Every accepted source row, as received. Append-only audit trail."""

    __tablename__ = "raw_records"
    __table_args__ = (UniqueConstraint("tenant_id", "content_hash"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(64))
    member_key: Mapped[str] = mapped_column(String(64))
    content_hash: Mapped[str] = mapped_column(String(64))
    event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # when the source says this row was true
    schema_version: Mapped[str] = mapped_column(String(4), default="1", server_default="1")
    payload: Mapped[dict] = mapped_column(JSON)
    ingest_run_id: Mapped[int] = mapped_column(ForeignKey("ingest_runs.id"))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Quarantine(Base):
    """Rows we refused to merge, with the reason. Reviewable, never silently dropped."""

    __tablename__ = "quarantine"
    __table_args__ = (UniqueConstraint("tenant_id", "content_hash"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(64))
    member_key: Mapped[str | None] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(String(64))
    detail: Mapped[str | None] = mapped_column(String(300))
    content_hash: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON)
    ingest_run_id: Mapped[int] = mapped_column(ForeignKey("ingest_runs.id"))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Member(Base):
    """Golden record: one per (tenant_id, member_key)."""

    __tablename__ = "members"
    __table_args__ = (Index("ix_members_tenant_cm", "tenant_id", "care_manager"),)
    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    member_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    first_name: Mapped[str | None] = mapped_column(String(100))
    last_name: Mapped[str | None] = mapped_column(String(100))
    sex: Mapped[str | None] = mapped_column(String(8))
    birth_year: Mapped[int | None] = mapped_column(Integer)
    preferred_language: Mapped[str | None] = mapped_column(String(16))
    phone: Mapped[str | None] = mapped_column(String(32))  # as received
    phone_valid: Mapped[bool] = mapped_column(Boolean, default=False)
    care_manager: Mapped[str | None] = mapped_column(String(100))
    risk_score: Mapped[float | None] = mapped_column(Float)
    open_gaps: Mapped[list] = mapped_column(JSON, default=list)
    gap_cbp: Mapped[bool] = mapped_column(Boolean, default=False)
    gap_eed: Mapped[bool] = mapped_column(Boolean, default=False)
    last_contact_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_contact_outcome: Mapped[str | None] = mapped_column(String(32))
    opt_out_status: Mapped[str] = mapped_column(String(16))  # opted_out | not_opted_out | unknown
    opt_out_raw: Mapped[str | None] = mapped_column(String(16))
    # Set when a care manager records an `opted_out` outcome. Source merges never clear it.
    opted_out_via_outreach: Mapped[bool] = mapped_column(Boolean, default=False)
    deceased_date: Mapped[date | None] = mapped_column(Date)
    # Merge bookkeeping: which source row currently wins.
    event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    schema_version: Mapped[str] = mapped_column(String(4), default="1", server_default="1")
    # Same member_key arrived with a different name: merged as agreed, but listed for review.
    name_mismatch: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_false())
    winning_source: Mapped[str] = mapped_column(String(64))
    winning_hash: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Claim(Base):
    """Context only: claims never close a source gap flag."""

    __tablename__ = "claims"
    __table_args__ = (UniqueConstraint("tenant_id", "content_hash"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64))
    member_key: Mapped[str] = mapped_column(String(64), index=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    code: Mapped[str] = mapped_column(String(32))
    service_date: Mapped[date | None] = mapped_column(Date)
    received_date: Mapped[date | None] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(String(100))


class Outcome(Base):
    """Outreach outcomes recorded through this service (persisted, append-only)."""

    __tablename__ = "outcomes"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    member_key: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(32))
    contacted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(String(500))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
