"""Who may be contacted, and in what order. Pure functions over golden records."""
from datetime import datetime, timezone

from app.models import Member
from app.normalize import as_utc

WORKLIST_MEASURES = ("CBP", "EED")
_NEVER = datetime.min.replace(tzinfo=timezone.utc)


def do_not_contact_reason(m: Member) -> str | None:
    if m.deceased_date is not None:
        return "deceased"
    if m.opted_out_via_outreach or m.opt_out_status == "opted_out":
        return "opted_out"
    if m.opt_out_status != "not_opted_out":
        return "opt_out_unknown"  # blank/unrecognized consent: do not assume permission
    return None


def worklist_gaps(m: Member) -> list[str]:
    return [g for g in WORKLIST_MEASURES if g in (m.open_gaps or [])]


def priority_key(m: Member):
    """More open target gaps first, then higher risk, then never/longest-ago contacted."""
    return (-len(worklist_gaps(m)), -(m.risk_score or 0.0), as_utc(m.last_contact_at) or _NEVER, m.member_key)


def flags(m: Member) -> list[str]:
    out = []
    if not m.phone_valid or m.last_contact_outcome == "wrong_number":
        out.append("fix_phone")
    if m.last_contact_at is None:
        out.append("never_contacted")
    return out


def build_worklist(members: list[Member]) -> tuple[list[Member], list[tuple[Member, str]]]:
    """Return (ranked contactable members, [(member, exclusion reason)]) for members with an open target gap."""
    eligible, excluded = [], []
    for m in members:
        if not worklist_gaps(m):
            continue
        reason = do_not_contact_reason(m)
        if reason:
            excluded.append((m, reason))
        else:
            eligible.append(m)
    return sorted(eligible, key=priority_key), sorted(excluded, key=lambda pair: pair[0].member_key)
