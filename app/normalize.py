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


def parse_timestamp(value, field: str = "last_contact_at") -> datetime | None:
    """ISO-8601 with an explicit offset ('Z', '-05:00', ...) -> aware UTC datetime."""
    if value in (None, ""):
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise Rejected("bad_timestamp", f"{field} is not ISO-8601")
    if dt.tzinfo is None:
        raise Rejected("bad_timestamp", f"{field} has no UTC offset")
    return dt.astimezone(timezone.utc)


# Atlasyn v2 consent says whether we MAY contact; anything but granted/revoked is unknown (= do not contact).
V2_CONSENT = {"granted": "not_opted_out", "revoked": "opted_out"}
V1_ONLY_FIELDS = ("sex", "birth_year")  # not in v2: a v2 row leaves them as they were
OUTCOME_ALIASES = {"left_voicemail": "voicemail"}  # v2 spelling seen in the overlap export


def from_v2(row: dict) -> dict:
    """Map a v2 record onto v1 field names (atlasyn_v2_changelog), so both versions share one merge path."""
    def get(*path):
        value = row
        for step in path:
            value = value.get(step) if isinstance(value, dict) else None
        return value

    gaps = get("gaps") or []
    if not isinstance(gaps, list) or not all(isinstance(g, dict) for g in gaps):
        raise Rejected("bad_open_gaps", "gaps is not a list of {measure, status}")
    return {
        "member_key": row.get("member_id"),
        "source": row.get("source"),
        "first_name": get("name", "given"),
        "last_name": get("name", "family"),
        "phone": get("contact", "phone"),
        "preferred_language": get("contact", "language"),
        "care_manager": get("assignment", "care_manager"),
        "risk_score": get("risk", "score"),
        "open_gaps": [g.get("measure") for g in gaps if g.get("status") == "open"],
        "last_contact_at": get("last_contact", "at"),
        "last_contact_outcome": get("last_contact", "outcome"),
        "outreach_opt_out": get("consent", "outreach", "status"),
        "deceased_date": get("vital_status", "deceased_on"),
    }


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
    """Return a MemberRow, or raise Rejected(reason) for quarantine. Accepts v1 and v2 records."""
    digest = content_hash(row)  # of the row exactly as received
    schema_version = "2" if str(row.get("schema_version")) == "2" else "1"
    if schema_version == "2":
        as_of = parse_timestamp(row.get("source_updated_at"), "source_updated_at")
        if as_of is None:
            raise Rejected("missing_as_of", "v2 record has no source_updated_at")
        if as_of >= future_cutoff(snapshot_date, now):
            raise Rejected("future_dated", "source_updated_at is in the future")
        row = from_v2(row)
    else:
        as_of = end_of_day(snapshot_date)  # a v1 row is true as of the end of its export day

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
    opt_out_status = (V2_CONSENT.get(opt_out_raw, "unknown") if schema_version == "2"
                      else normalize_opt_out(opt_out_raw))
    fields = {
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
        "last_contact_outcome": OUTCOME_ALIASES.get(row.get("last_contact_outcome"),
                                                    row.get("last_contact_outcome")),
        "opt_out_status": opt_out_status,
        "opt_out_raw": None if opt_out_raw is None else str(opt_out_raw)[:16],
        "deceased_date": parse_date(row.get("deceased_date"), "deceased_date"),
    }
    if schema_version == "2":
        for name in V1_ONLY_FIELDS:
            del fields[name]
    return MemberRow(
        member_key=key,
        source=str(row.get("source") or default_source),
        content_hash=digest,
        event_at=event_at,
        as_of=as_of,
        schema_version=schema_version,
        fields=fields,
    )


_FLOOR = datetime.min.replace(tzinfo=timezone.utc)


def merge_rank(as_of: datetime | None, event_at: datetime | None, digest: str) -> tuple:
    """Later as-of date wins; then later last contact; then hash, so load order never matters. Null = oldest."""
    return (as_of or _FLOOR, event_at or _FLOOR, digest)
