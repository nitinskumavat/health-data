from datetime import date, datetime, timezone

import pytest

from app.normalize import Rejected, merge_rank, normalize_member, normalize_opt_out, parse_timestamp, phone_is_valid

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
SNAPSHOT = date(2026, 12, 11)


def row(**over):
    base = {"member_key": "SYN-M-000001", "open_gaps": ["CBP"], "risk_score": 1.0,
            "last_contact_at": "2026-10-01T10:00:00Z", "outreach_opt_out": "N", "deceased_date": None}
    return {**base, **over}


@pytest.mark.parametrize("raw,expected", [
    ("Y", "opted_out"), ("yes", "opted_out"), ("TRUE", "opted_out"), ("1", "opted_out"),
    ("N", "not_opted_out"), ("no", "not_opted_out"), ("0", "not_opted_out"), ("false", "not_opted_out"),
    ("", "unknown"), (None, "unknown"), ("maybe", "unknown"),
])
def test_opt_out_variants(raw, expected):
    assert normalize_opt_out(raw) == expected


def test_offsets_normalize_to_utc():
    assert parse_timestamp("2026-09-14T16:55:00-06:00") == datetime(2026, 9, 14, 22, 55, tzinfo=timezone.utc)
    assert parse_timestamp("2026-09-30T11:29:00-05:00") == datetime(2026, 9, 30, 16, 29, tzinfo=timezone.utc)
    assert parse_timestamp("2026-08-24T18:48:00Z") == datetime(2026, 8, 24, 18, 48, tzinfo=timezone.utc)


def test_offset_comparison_uses_utc_not_wall_clock():
    # 17:00-06:00 is 23:00Z, which is later than 20:00Z even though "17" < "20".
    assert parse_timestamp("2026-10-01T17:00:00-06:00") > parse_timestamp("2026-10-01T20:00:00Z")


def test_naive_timestamp_rejected():
    with pytest.raises(Rejected) as exc:
        parse_timestamp("2026-10-01T10:00:00")
    assert exc.value.reason == "bad_timestamp"


@pytest.mark.parametrize("key,reason", [(None, "missing_key"), ("", "missing_key"), ("12345", "malformed_key")])
def test_bad_keys_rejected(key, reason):
    with pytest.raises(Rejected) as exc:
        normalize_member(row(member_key=key), "atlasyn", SNAPSHOT, NOW)
    assert exc.value.reason == reason


def test_key_is_trimmed_and_uppercased():
    assert normalize_member(row(member_key=" syn-m-000001 "), "atlasyn", SNAPSHOT, NOW).member_key == "SYN-M-000001"


def test_event_after_snapshot_is_future_dated():
    with pytest.raises(Rejected) as exc:
        normalize_member(row(last_contact_at="2026-12-20T06:00:00Z"), "atlasyn", SNAPSHOT, NOW)
    assert exc.value.reason == "future_dated"
    # Late on the snapshot day itself is fine.
    normalize_member(row(last_contact_at="2026-12-11T23:59:00Z"), "atlasyn", SNAPSHOT, NOW)


def test_merge_rank_prefers_later_as_of_then_later_contact():
    early, late = parse_timestamp("2026-09-01T00:00:00Z"), parse_timestamp("2026-10-01T00:00:00Z")
    assert merge_rank(late, early, "a") > merge_rank(early, late, "b")  # as-of date decides first
    assert merge_rank(early, late, "a") > merge_rank(early, early, "b")  # same as-of: later contact wins
    assert merge_rank(early, early, "a") > merge_rank(early, None, "b")  # no contact counts as oldest
    # Everything equal: exactly one side wins regardless of arrival order.
    assert (merge_rank(late, late, "b") > merge_rank(late, late, "a")) != (
        merge_rank(late, late, "a") > merge_rank(late, late, "b"))


@pytest.mark.parametrize("phone,ok", [("(313) 555-0185", True), ("(313) 555-01", False), ("5550100", False),
                                      ("000-000-0000", False), ("N/A", False), ("", False), (None, False)])
def test_phone_validity(phone, ok):
    assert phone_is_valid(phone) is ok
