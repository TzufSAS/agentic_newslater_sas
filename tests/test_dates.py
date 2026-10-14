from datetime import datetime, timedelta, timezone

import pytest

from digest.dates import parse_legacy_date

UTC = timezone.utc
NOW = datetime(2026, 10, 14, 8, 30, tzinfo=UTC)


def noon(y, m, d):
    return datetime(y, m, d, 12, 0, tzinfo=UTC)


CASES = [
    # --- SAS Blogs ("%B %d, %Y", padded and unpadded) ---
    ("February 07, 2026", noon(2026, 2, 7)),
    ("February 7, 2026", noon(2026, 2, 7)),
    ("  September 8, 2026 ", noon(2026, 9, 8)),
    ("Feb 7, 2026", noon(2026, 2, 7)),
    # --- ISO ---
    ("2026-02-07", noon(2026, 2, 7)),
    ("2026-02-07T10:15:00Z", datetime(2026, 2, 7, 10, 15, tzinfo=UTC)),
    ("2026-09-08T13:12:01-04:00", datetime(2026, 9, 8, 17, 12, 1, tzinfo=UTC)),
    ("2026-02-07T23:30:00+02:00", datetime(2026, 2, 7, 21, 30, tzinfo=UTC)),
    ("2026-02-07T10:15:00", datetime(2026, 2, 7, 10, 15, tzinfo=UTC)),
    # --- SAS Communities ---
    ("yesterday", NOW - timedelta(days=1)),
    ("Yesterday", NOW - timedelta(days=1)),
    ("just now", NOW),
    ("a moment ago", NOW),
    ("5 minutes ago", NOW - timedelta(minutes=5)),
    ("1 minute ago", NOW - timedelta(minutes=1)),
    ("2 hours ago", NOW - timedelta(hours=2)),
    ("an hour ago", NOW - timedelta(hours=1)),
    ("30 seconds ago", NOW - timedelta(seconds=30)),
    ("1 day ago", NOW - timedelta(days=1)),
    ("3 days ago", NOW - timedelta(days=3)),
    ("2 weeks ago", NOW - timedelta(days=14)),
    ("1 month ago", NOW - timedelta(days=30)),
    ("4 months ago", NOW - timedelta(days=120)),
    ("1 year ago", NOW - timedelta(days=365)),
    ("2 years ago", NOW - timedelta(days=730)),
    ("12-15-2025", noon(2025, 12, 15)),
    ("02-07-2026", noon(2026, 2, 7)),
    ("2-7-2026", noon(2026, 2, 7)),
    ("‎12-15-2025‎", noon(2025, 12, 15)),
    ("‎10-13-2026", noon(2026, 10, 13)),
    # --- YouTube channel page ---
    ("Streamed 3 days ago", NOW - timedelta(days=3)),
    ("Premiered 1 month ago", NOW - timedelta(days=30)),
    ("7 days ago", NOW - timedelta(days=7)),
    # Hebrew UI
    ("אתמול", NOW - timedelta(days=1)),
    ("לפני 3 ימים", NOW - timedelta(days=3)),
    ("לפני 1 יום", NOW - timedelta(days=1)),
    ("לפני יום", NOW - timedelta(days=1)),
    ("לפני יומיים", NOW - timedelta(days=2)),
    ("לפני שעה", NOW - timedelta(hours=1)),
    ("לפני 5 שעות", NOW - timedelta(hours=5)),
    ("לפני דקות", NOW),
    # --- garbage ---
    ("", None),
    ("   ", None),
    ("‎", None),
    ("not a date", None),
    ("February 30, 2026", None),
    ("13-45-2026", None),
    ("2026-13-01", None),
    ("Read More", None),
]


@pytest.mark.parametrize("text,expected", CASES, ids=[repr(c[0]) for c in CASES])
def test_parse_legacy_date(text, expected):
    got = parse_legacy_date(text, NOW)
    assert got == expected
    if got is not None:
        assert got.tzinfo is not None and got.utcoffset() == timedelta(0)


def test_non_utc_now_is_normalized_to_utc():
    now_il = NOW.astimezone(timezone(timedelta(hours=3)))
    got = parse_legacy_date("2 hours ago", now_il)
    assert got == NOW - timedelta(hours=2)
    assert got.utcoffset() == timedelta(0)


def test_naive_now_rejected():
    with pytest.raises(ValueError):
        parse_legacy_date("yesterday", datetime(2026, 10, 14))
