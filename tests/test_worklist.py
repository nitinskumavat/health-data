from datetime import date, datetime, timezone

from app.models import Member
from app.worklist import build_worklist, do_not_contact_reason, flags


def member(key, gaps=("CBP",), risk=1.0, contact=None, opt="not_opted_out", **over):
    fields = {"deceased_date": None, "opted_out_via_outreach": False, "phone_valid": True,
              "last_contact_outcome": None, **over}
    return Member(tenant_id="t", member_key=key, open_gaps=list(gaps), risk_score=risk, last_contact_at=contact,
                  opt_out_status=opt, **fields)


def keys(items):
    return [m.member_key for m in items]


def test_both_gaps_outrank_higher_risk_single_gap():
    ranked, _ = build_worklist([member("single", ("CBP",), risk=4.0), member("both", ("CBP", "EED"), risk=1.0)])
    assert keys(ranked) == ["both", "single"]


def test_higher_risk_first_within_same_gap_count():
    ranked, _ = build_worklist([member("low", risk=1.0), member("high", risk=3.0)])
    assert keys(ranked) == ["high", "low"]


def test_never_contacted_then_oldest_contact_breaks_risk_ties():
    old = datetime(2026, 8, 1, tzinfo=timezone.utc)
    recent = datetime(2026, 12, 1, tzinfo=timezone.utc)
    ranked, _ = build_worklist([member("recent", contact=recent), member("never"), member("old", contact=old)])
    assert keys(ranked) == ["never", "old", "recent"]


def test_do_not_contact_members_are_excluded_with_reason():
    ranked, excluded = build_worklist([
        member("ok"),
        member("dead", deceased_date=date(2026, 11, 16)),
        member("optout", opt="opted_out"),
        member("blank", opt="unknown"),
    ])
    assert keys(ranked) == ["ok"]
    assert {m.member_key: r for m, r in excluded} == {"dead": "deceased", "optout": "opted_out",
                                                      "blank": "opt_out_unknown"}


def test_deceased_wins_over_other_reasons():
    assert do_not_contact_reason(member("x", opt="opted_out", deceased_date=date(2026, 1, 1))) == "deceased"


def test_opt_out_recorded_by_outreach_excludes():
    m = member("x")
    m.opted_out_via_outreach = True
    assert do_not_contact_reason(m) == "opted_out"


def test_members_without_target_gaps_are_not_listed():
    ranked, excluded = build_worklist([member("other", gaps=("COL",)), member("none", gaps=())])
    assert ranked == [] and excluded == []


def test_fix_phone_flag_for_invalid_phone_or_wrong_number():
    assert "fix_phone" in flags(member("x", phone_valid=False))
    assert "fix_phone" in flags(member("y", last_contact_outcome="wrong_number"))
    assert "fix_phone" not in flags(member("z"))
