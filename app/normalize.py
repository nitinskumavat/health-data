"""Validate and normalize one source member row. Pure functions, no DB."""
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

KEY_PATTERN = re.compile(r"^SYN-M-\d{6}$")  # quickstart: "Identifiers look like SYN-M-000123"

OPT_OUT_YES = {"y", "yes", "true", "1"}
OPT_OUT_NO = {"n", "no", "false", "0"}


class Rejected(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


@dataclass
class MemberRow:
    member_key: str
    source: str
    content_hash: str
    event_at: datetime | None  # last contact
    as_of: datetime | None  # when the source says this row was true
    fields: dict  # columns for the golden record
    schema_version: str = "1"


def content_hash(row: dict) -> str:
    canonical = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def as_utc(dt: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; everything we store is UTC."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def parse_timestamp(value) -> datetime | None:
    """ISO-8601 with an explicit offset ('Z', '-05:00', ...) -> aware UTC datetime."""
    if value in (None, ""):
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise Rejected("bad_timestamp", "last_contact_at is not ISO-8601")
    if dt.tzinfo is None:
        raise Rejected("bad_timestamp", "last_contact_at has no UTC offset")
    return dt.astimezone(timezone.utc)


def parse_date(value, field: str) -> date | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise Rejected("bad_date", f"{field} is not YYYY-MM-DD")


def normalize_opt_out(value) -> str:
    text = "" if value is None else str(value).strip().lower()
    if text in OPT_OUT_YES:
        return "opted_out"
    if text in OPT_OUT_NO:
        return "not_opted_out"
    return "unknown"  # blank or unrecognized: treated as do-not-contact downstream


def phone_is_valid(value) -> bool:
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return len(digits) == 10 and digits != "0" * 10


def end_of_day(day: date | None) -> datetime | None:
    return datetime.combine(day + timedelta(days=1), time.min, tzinfo=timezone.utc) if day else None


def future_cutoff(snapshot_date: date | None, now: datetime) -> datetime:
    """Event times after the export's snapshot day (or after now) cannot be real yet."""
    return min(now, end_of_day(snapshot_date) or now)


def normalize_member(row: dict, default_source: str, snapshot_date: date | None, now: datetime) -> MemberRow:
    """Return a MemberRow, or raise Rejected(reason) for quarantine."""
    key = row.get("member_key")
    if not isinstance(key, str) or not key.strip():
        raise Rejected("missing_key")
    key = key.strip().upper()
    if not KEY_PATTERN.match(key):
        raise Rejected("malformed_key", "member_key does not match SYN-M-NNNNNN")

    event_at = parse_timestamp(row.get("last_contact_at"))
    if event_at is not None and event_at >= future_cutoff(snapshot_date, now):
        raise Rejected("future_dated", "last_contact_at is after the export snapshot")

    gaps = row.get("open_gaps") or []
    if not isinstance(gaps, list) or not all(isinstance(g, str) for g in gaps):
        raise Rejected("bad_open_gaps", "open_gaps is not a list of codes")
    gaps = sorted({g.strip().upper() for g in gaps})

    risk = row.get("risk_score")
    if risk is not None and (isinstance(risk, bool) or not isinstance(risk, (int, float))):
        raise Rejected("bad_risk_score")

    opt_out_raw = row.get("outreach_opt_out")
    return MemberRow(
        member_key=key,
        source=str(row.get("source") or default_source),
        content_hash=content_hash(row),
        event_at=event_at,
        as_of=end_of_day(snapshot_date),  # a v1 row is true as of the end of its export day
        fields={
            "first_name": row.get("first_name"),
            "last_name": row.get("last_name"),
            "sex": row.get("sex"),
            "birth_year": row.get("birth_year"),
            "preferred_language": row.get("preferred_language"),
            "phone": row.get("phone"),
            "phone_valid": phone_is_valid(row.get("phone")),
            "care_manager": (row.get("care_manager") or "").strip() or None,
            "risk_score": float(risk) if risk is not None else None,
            "open_gaps": gaps,
            "gap_cbp": "CBP" in gaps,
            "gap_eed": "EED" in gaps,
            "last_contact_at": event_at,
            "last_contact_outcome": row.get("last_contact_outcome"),
            "opt_out_status": normalize_opt_out(opt_out_raw),
            "opt_out_raw": None if opt_out_raw is None else str(opt_out_raw)[:16],
            "deceased_date": parse_date(row.get("deceased_date"), "deceased_date"),
        },
    )


_FLOOR = datetime.min.replace(tzinfo=timezone.utc)


def merge_rank(as_of: datetime | None, event_at: datetime | None, digest: str) -> tuple:
    """Later as-of date wins; then later last contact; then hash, so load order never matters. Null = oldest."""
    return (as_of or _FLOOR, event_at or _FLOOR, digest)
