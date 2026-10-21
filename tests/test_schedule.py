from datetime import date, datetime, timedelta, timezone

import pytest

from digest.schedule import (
    CADENCES,
    ISSUE_KINDS,
    RULES,
    TZ,
    CadenceRules,
    IssueSpec,
    content_label,
    is_send_day,
    issue_spec,
    local_date,
    next_send_date,
    period_key,
    period_start,
)

UTC = timezone.utc
D = date.fromisoformat

# Sun 25 Oct 2026 .. Sat 31 Oct 2026 (Israel leaves summer time on Sun 25 Oct).
WEEK = [date(2026, 10, 25) + timedelta(days=i) for i in range(7)]
NOW = datetime(2026, 10, 25, 4, 15, tzinfo=UTC)  # 06:15 local, Sunday
LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


def _days(first: str, last: str):
    d, end = D(first), D(last)
    while d <= end:
        yield d
        d += timedelta(days=1)


# --- rules ---------------------------------------------------------------------------------------

def test_rules_values():
    assert tuple(RULES) == ISSUE_KINDS
    assert RULES["daily"] == CadenceRules(8, 3, 1, timedelta(days=7))
    assert RULES["weekly"] == CadenceRules(10, 4, 2, timedelta(days=14))
    assert RULES["monthly"] == CadenceRules(15, 6, 2, timedelta(days=45))
    assert RULES["welcome"] == CadenceRules(8, 3, 2, timedelta(days=7))


def test_rules_are_immutable():
    with pytest.raises(TypeError):
        RULES["daily"] = CadenceRules(1, 1, 1, timedelta(days=1))  # type: ignore[index]
    with pytest.raises(AttributeError):
        RULES["daily"].cap = 99  # type: ignore[misc]


# --- send days -----------------------------------------------------------------------------------

def test_is_send_day_full_week():
    assert [d.strftime("%a") for d in WEEK] == ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    assert [is_send_day(d) for d in WEEK] == [True, True, True, True, True, False, False]


def test_dates_reject_datetimes():
    # a UTC datetime passed as the local day is exactly the wrong-day bug; refuse it
    with pytest.raises(TypeError):
        is_send_day(datetime(2026, 10, 25, tzinfo=UTC))
    with pytest.raises(TypeError):
        period_start("weekly", datetime(2026, 10, 25))


# --- periods -------------------------------------------------------------------------------------

def test_daily_period_is_the_day():
    for d in WEEK:
        assert period_start("daily", d) == d
        assert period_key("daily", d) == f"d:{d.isoformat()}"


def test_weekly_period_every_weekday_including_saturday():
    for d in WEEK:
        assert period_start("weekly", d) == D("2026-10-25")
        assert period_key("weekly", d) == "w:2026-10-25"
    # the Saturday before belongs to the week started the previous Sunday
    assert period_key("weekly", D("2026-10-24")) == "w:2026-10-18"
    assert period_key("weekly", D("2026-11-01")) == "w:2026-11-01"


def test_monthly_period_when_first_is_a_sunday():
    assert period_key("monthly", D("2026-11-01")) == "m:2026-11-01"
    assert period_key("monthly", D("2026-11-30")) == "m:2026-11-01"
    # the day before belongs to October's period (first Sunday 2026-10-04)
    assert period_key("monthly", D("2026-10-31")) == "m:2026-10-04"


def test_monthly_period_when_first_is_not_a_sunday():
    for d in _days("2026-12-01", "2026-12-05"):
        assert period_start("monthly", d) == D("2026-11-01"), d
        assert period_key("monthly", d) == "m:2026-11-01"
    for d in _days("2026-12-06", "2026-12-31"):
        assert period_key("monthly", d) == "m:2026-12-06", d


def test_monthly_period_year_boundary():
    assert period_key("monthly", D("2027-01-01")) == "m:2026-12-06"
    assert period_key("monthly", D("2027-01-02")) == "m:2026-12-06"
    assert period_key("monthly", D("2027-01-03")) == "m:2027-01-03"


@pytest.mark.parametrize("cadence", CADENCES)
def test_period_start_is_on_or_before_and_stable(cadence):
    for d in _days("2026-09-01", "2027-03-31"):
        start = period_start(cadence, d)
        assert start <= d
        assert period_start(cadence, start) == start
        if cadence != "daily":
            assert start.weekday() == 6  # Sunday
            assert d - start < timedelta(days=42)


@pytest.mark.parametrize("fn", [period_start, period_key, next_send_date])
def test_unknown_cadence(fn):
    with pytest.raises(ValueError, match="cadence"):
        fn("hourly", D("2026-10-25"))
    with pytest.raises(ValueError, match="cadence"):
        fn("welcome", D("2026-10-25"))  # an issue kind, not a cadence


# --- labels --------------------------------------------------------------------------------------

def test_daily_label():
    assert content_label("daily", D("2026-10-25")) == "Sun 25 Oct"
    assert content_label("daily", D("2026-10-01")) == "Thu 1 Oct"  # no leading zero


def test_weekly_label_is_the_previous_week():
    assert content_label("weekly", D("2026-10-25")) == "week of 18 Oct"
    assert content_label("weekly", D("2026-10-26")) == "week of 18 Oct"  # Monday catch-up
    assert content_label("weekly", D("2026-11-01")) == "week of 25 Oct"
    assert content_label("weekly", D("2026-10-04")) == "week of 27 Sep"


def test_monthly_label_is_the_previous_month():
    assert content_label("monthly", D("2026-12-06")) == "November"
    assert content_label("monthly", D("2026-12-07")) == "November"  # catch-up
    assert content_label("monthly", D("2026-11-01")) == "October"
    assert content_label("monthly", D("2027-01-03")) == "December"


def test_welcome_label_is_empty():
    assert content_label("welcome", D("2026-10-25")) == ""


def test_unknown_kind_label():
    with pytest.raises(ValueError, match="kind"):
        content_label("yearly", D("2026-10-25"))


# --- next send date ------------------------------------------------------------------------------

@pytest.mark.parametrize("cadence, d, expected", [
    ("daily", "2026-10-22", "2026-10-25"),    # Thu -> Sun
    ("daily", "2026-10-23", "2026-10-25"),    # Fri -> Sun
    ("daily", "2026-10-24", "2026-10-25"),    # Sat -> Sun
    ("daily", "2026-10-25", "2026-10-26"),    # Sun -> Mon
    ("weekly", "2026-10-25", "2026-11-01"),   # Sun -> next Sun
    ("weekly", "2026-10-27", "2026-11-01"),   # Tue -> next Sun
    ("weekly", "2026-10-31", "2026-11-01"),   # Sat -> next day
    ("monthly", "2026-10-26", "2026-11-01"),
    ("monthly", "2026-11-01", "2026-12-06"),
    ("monthly", "2026-12-02", "2026-12-06"),
    ("monthly", "2026-12-06", "2027-01-03"),  # year boundary
])
def test_next_send_date(cadence, d, expected):
    assert next_send_date(cadence, D(d)) == D(expected)


@pytest.mark.parametrize("cadence", CADENCES)
def test_next_send_date_is_the_next_period_start_send_day(cadence):
    # brute force: the first later send day that starts a period
    for d in _days("2026-09-01", "2027-02-28"):
        x = d + timedelta(days=1)
        while not (is_send_day(x) and period_start(cadence, x) == x):
            x += timedelta(days=1)
        assert next_send_date(cadence, d) == x, d


# --- issue_spec ----------------------------------------------------------------------------------

@pytest.mark.parametrize("cadence", CADENCES)
@pytest.mark.parametrize("day", ["2026-10-23", "2026-10-24"])  # Fri, Sat
def test_issue_spec_none_on_weekend(cadence, day):
    now = datetime.combine(D(day), datetime.min.time(), tzinfo=TZ) + timedelta(hours=7)
    for is_new in (False, True):
        assert issue_spec(cadence, LONG_AGO, D(day), now, is_new=is_new, has_issue=False) is None


@pytest.mark.parametrize("cadence", CADENCES)
def test_issue_spec_none_when_period_decided(cadence):
    for is_new in (False, True):
        assert issue_spec(cadence, LONG_AGO, D("2026-10-25"), NOW,
                          is_new=is_new, has_issue=True) is None


@pytest.mark.parametrize("cadence", CADENCES)
def test_issue_spec_welcome_ignores_sign_up_time(cadence):
    created = NOW - timedelta(hours=1)
    spec = issue_spec(cadence, created, D("2026-10-25"), NOW, is_new=True, has_issue=False)
    assert spec == IssueSpec(
        kind="welcome",
        period_key=period_key(cadence, D("2026-10-25")),
        label="",
        window_start=NOW - timedelta(days=7),
        rules=RULES["welcome"],
    )


def test_issue_spec_welcome_counts_as_the_cadence_period():
    # Monday: a weekly subscriber's welcome takes this week's slot
    now = datetime(2026, 10, 26, 4, 15, tzinfo=UTC)
    spec = issue_spec("weekly", now, D("2026-10-26"), now, is_new=True, has_issue=False)
    assert spec.period_key == "w:2026-10-25"
    spec = issue_spec("monthly", now, D("2026-10-26"), now, is_new=True, has_issue=False)
    assert spec.period_key == "m:2026-10-04"


@pytest.mark.parametrize("cadence", CADENCES)
def test_issue_spec_regular_window_old_subscriber(cadence):
    spec = issue_spec(cadence, LONG_AGO, D("2026-10-25"), NOW, is_new=False, has_issue=False)
    assert spec.kind == cadence
    assert spec.rules is RULES[cadence]
    assert spec.window_start == NOW - RULES[cadence].max_age
    assert spec.period_key == period_key(cadence, D("2026-10-25"))
    assert spec.label == content_label(cadence, D("2026-10-25"))


@pytest.mark.parametrize("cadence", CADENCES)
def test_issue_spec_regular_window_recent_subscriber(cadence):
    created = NOW - timedelta(days=3)
    spec = issue_spec(cadence, created, D("2026-10-25"), NOW, is_new=False, has_issue=False)
    assert spec.window_start == created


def test_issue_spec_labels_and_keys():
    spec = issue_spec("daily", LONG_AGO, D("2026-10-25"), NOW, is_new=False, has_issue=False)
    assert (spec.period_key, spec.label) == ("d:2026-10-25", "Sun 25 Oct")
    monday = datetime(2026, 10, 26, 4, 15, tzinfo=UTC)
    spec = issue_spec("weekly", LONG_AGO, D("2026-10-26"), monday, is_new=False, has_issue=False)
    assert (spec.period_key, spec.label) == ("w:2026-10-25", "week of 18 Oct")
    first_sunday = datetime(2026, 12, 6, 4, 15, tzinfo=UTC)
    spec = issue_spec("monthly", LONG_AGO, D("2026-12-06"), first_sunday,
                      is_new=False, has_issue=False)
    assert (spec.period_key, spec.label) == ("m:2026-12-06", "November")


def test_issue_spec_window_is_utc():
    created = datetime(2026, 10, 23, 9, 0, tzinfo=TZ)  # 09:00 IDT = 06:00Z
    now_local = NOW.astimezone(TZ)
    spec = issue_spec("daily", created, D("2026-10-25"), now_local, is_new=False, has_issue=False)
    assert spec.window_start == datetime(2026, 10, 23, 6, 0, tzinfo=UTC)
    assert spec.window_start.tzinfo is UTC
    spec = issue_spec("daily", LONG_AGO, D("2026-10-25"), now_local, is_new=True, has_issue=False)
    assert spec.window_start.tzinfo is UTC
    assert spec.window_start == NOW - timedelta(days=7)


def test_issue_spec_rejects_unknown_cadence_even_on_a_weekend():
    for day in ("2026-10-25", "2026-10-24"):
        with pytest.raises(ValueError, match="cadence"):
            issue_spec("hourly", LONG_AGO, D(day), NOW, is_new=False, has_issue=False)


def test_issue_spec_rejects_naive_datetimes():
    naive = datetime(2026, 10, 25, 4, 15)
    with pytest.raises(ValueError, match="created_at"):
        issue_spec("daily", naive, D("2026-10-25"), NOW, is_new=False, has_issue=False)
    with pytest.raises(ValueError, match="now"):
        issue_spec("daily", LONG_AGO, D("2026-10-25"), naive, is_new=False, has_issue=False)
    with pytest.raises(ValueError, match="now"):  # even when the result would be None
        issue_spec("daily", LONG_AGO, D("2026-10-24"), naive, is_new=False, has_issue=True)


# --- DST: local dates, not UTC dates ------------------------------------------------------------

@pytest.mark.parametrize("instant, local_clock", [
    (datetime(2026, 10, 24, 21, 30, tzinfo=UTC), "00:30"),  # IDT (UTC+3), UTC date is still Sat 24
    (datetime(2026, 10, 25, 4, 15, tzinfo=UTC), "06:15"),   # IST (UTC+2), after the switch
    (datetime(2026, 10, 25, 5, 15, tzinfo=UTC), "07:15"),
])
def test_local_date_around_the_winter_switch(instant, local_clock):
    assert instant.astimezone(TZ).strftime("%H:%M") == local_clock
    assert instant.astimezone(TZ).date() == D("2026-10-25")
    assert local_date(instant) == D("2026-10-25")
    today = local_date(instant)
    assert is_send_day(today)
    assert period_key("daily", today) == "d:2026-10-25"
    assert period_key("weekly", today) == "w:2026-10-25"
    spec = issue_spec("weekly", LONG_AGO, today, instant, is_new=False, has_issue=False)
    assert spec.period_key == "w:2026-10-25"
    assert spec.label == "week of 18 Oct"


def test_utc_date_would_pick_the_wrong_day():
    instant = datetime(2026, 10, 24, 21, 30, tzinfo=UTC)
    utc_day = instant.date()
    assert utc_day == D("2026-10-24") and not is_send_day(utc_day)
    assert period_key("weekly", utc_day) == "w:2026-10-18"
    assert issue_spec("weekly", LONG_AGO, utc_day, instant, is_new=False, has_issue=False) is None
    assert issue_spec("weekly", LONG_AGO, local_date(instant), instant,
                      is_new=False, has_issue=False) is not None


def test_local_date_summer_time_and_other_zones():
    assert local_date(datetime(2026, 10, 24, 4, 15, tzinfo=UTC)) == D("2026-10-24")  # 07:15 IDT
    assert local_date(datetime(2026, 10, 24, 20, 59, tzinfo=UTC)) == D("2026-10-24")  # 23:59 IDT
    assert local_date(datetime(2026, 10, 24, 21, 0, tzinfo=UTC)) == D("2026-10-25")
    eastern = timezone(timedelta(hours=-4))
    assert local_date(datetime(2026, 10, 24, 18, 0, tzinfo=eastern)) == D("2026-10-25")


def test_local_date_rejects_naive():
    with pytest.raises(ValueError, match="now"):
        local_date(datetime(2026, 10, 25, 4, 15))
