import hashlib
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from digest.subscribers import (
    ADMIN_PROFILE_ID,
    FileSubscribers,
    InactiveRecord,
    LoadResult,
    Subscriber,
    changes_since,
    finalize,
    parse_record,
    parse_records,
    profile_id_for,
)
from digest.topics import OTHER_GROUP, Group, Taxonomy, Topic, load_taxonomy

REPO = Path(__file__).parent.parent
FIXTURE = REPO / "tests" / "fixtures" / "subscribers.yaml"

SECRET = "secret.person@example.com"


def _topic(id_, group):
    return Topic(id_, group, id_.title(), "נושא", "Something.")


TAX = Taxonomy(
    version=1,
    guidance="g",
    groups=(
        Group("alpha", "Alpha", "אלפא", (_topic("alpha-one", "alpha"), _topic("alpha-two", "alpha"))),
        Group("beta", "Beta", "בטא", (_topic("beta-one", "beta"),)),
        Group(OTHER_GROUP, "Other", "אחר", (), subscribable=False),
    ),
    retired={"old-alpha": "alpha", "old-one": "beta-one"},
)


@pytest.fixture(scope="module")
def real():
    return load_taxonomy(REPO / "topics.yaml")


def _record(**over):
    rec = {
        "email": "dana@example.com",
        "topics": ["alpha"],
        "cadence": "weekly",
        "created_at": datetime(2026, 9, 1, 8, 0, tzinfo=UTC),
        "active": True,
    }
    rec.update(over)
    return {k: v for k, v in rec.items() if v is not ...}  # `key=...` drops the key


def _sub(uid="u1", email="a@example.com", created=datetime(2026, 9, 1, tzinfo=UTC), profile_id=None, **over):
    return Subscriber(
        profile_id=profile_id or profile_id_for(uid),
        uid=uid,
        email=email,
        topics=over.pop("topics", frozenset({"alpha-one"})),
        choices=over.pop("choices", ("alpha-one",)),
        cadence=over.pop("cadence", "daily"),
        created_at=created,
        updated_at=over.pop("updated_at", None),
    )


# --- profile_id_for -------------------------------------------------------------------------


def test_profile_id_is_a_stable_hash_of_the_uid():
    pid = profile_id_for("abc123")
    assert pid == "fb-" + hashlib.sha256(b"abc123").hexdigest()[:16]
    assert pid == profile_id_for("abc123")
    assert len(pid) == 3 + 16
    assert profile_id_for("abc124") != pid


def test_profile_id_override_wins():
    assert profile_id_for("abc123", "tzuf") == "tzuf"
    assert profile_id_for("abc123", "a_b-9") == "a_b-9"
    assert profile_id_for("abc123", None) == profile_id_for("abc123")


@pytest.mark.parametrize("bad", [
    "", "Tzuf", "-x", "_x", "a b", "tzuf\n", "a@b.com", "tz/uf", 123, ["tzuf"],
])
def test_bad_profile_id_override_rejected(bad):
    with pytest.raises(ValueError, match="profile_id"):
        profile_id_for("abc123", bad)


def test_admin_profile_id_can_never_be_produced_or_accepted():
    assert ADMIN_PROFILE_ID == "_admin"
    with pytest.raises(ValueError):
        profile_id_for("abc123", ADMIN_PROFILE_ID)
    with pytest.raises(ValueError):
        _sub(profile_id=ADMIN_PROFILE_ID)
    assert profile_id_for("_admin") != ADMIN_PROFILE_ID  # a uid "_admin" is still hashed
    rec, _ = parse_record("u1", _record(), TAX)
    assert rec.profile_id != ADMIN_PROFILE_ID
    with pytest.raises(ValueError, match="profile_id"):
        parse_record("u1", _record(profile_id=ADMIN_PROFILE_ID), TAX)


def test_empty_uid_cannot_be_hashed():
    with pytest.raises(ValueError, match="uid"):
        profile_id_for("")


# --- Subscriber -----------------------------------------------------------------------------


def test_subscriber_validates_cadence_and_timezone():
    with pytest.raises(ValueError, match="cadence"):
        _sub(cadence="hourly")
    with pytest.raises(ValueError, match="lang must be one of en, he"):
        Subscriber("p", "u", "a@example.com", frozenset({"alpha-one"}), ("alpha-one",), "daily",
                   datetime(2026, 9, 1, tzinfo=UTC), lang="fr")
    with pytest.raises(ValueError, match="timezone"):
        _sub(created=datetime(2026, 9, 1))


def test_subscriber_created_at_is_normalised_to_utc():
    s = _sub(created=datetime(2026, 9, 1, 10, 0, tzinfo=timezone(timedelta(hours=3))))
    assert s.created_at == datetime(2026, 9, 1, 7, 0, tzinfo=UTC)
    assert s.created_at.utcoffset() == timedelta(0)


def test_subscriber_repr_hides_the_email():
    s = _sub(email=SECRET)
    assert SECRET not in repr(s) and SECRET not in str(s) and "example.com" not in repr(s)
    assert s.email == SECRET
    assert SECRET not in repr(LoadResult((s,), ("p",)))


# --- parse_record: valid --------------------------------------------------------------------


def test_valid_record():
    sub, warnings = parse_record("uid-1", _record(topics=["alpha-two", "beta"], cadence="daily"), TAX)
    assert warnings == []
    assert sub == Subscriber(
        profile_id=profile_id_for("uid-1"),
        uid="uid-1",
        email="dana@example.com",
        topics=frozenset({"alpha-two", "beta-one"}),
        choices=("alpha-two", "beta"),
        cadence="daily",
        created_at=datetime(2026, 9, 1, 8, 0, tzinfo=UTC),
    )
    assert sub.lang == "en"  # no lang in the record: English, as every record from before Hebrew


@pytest.mark.parametrize("lang, expected", [("he", "he"), ("en", "en"), (None, "en"), (..., "en")])
def test_lang(lang, expected):
    sub, warnings = parse_record("u", _record(lang=lang), TAX)
    assert (sub.lang, warnings) == (expected, [])


def test_email_is_stripped_but_keeps_its_case():
    sub, _ = parse_record("u", _record(email="  Dana.Cohen@Example.com\n"), TAX)
    assert sub.email == "Dana.Cohen@Example.com"


@pytest.mark.parametrize("cadence", ["daily", "weekly", "monthly"])
def test_all_cadences_accepted(cadence):
    sub, _ = parse_record("u", _record(cadence=cadence), TAX)
    assert sub.cadence == cadence


def test_profile_id_override_is_used():
    sub, _ = parse_record("u", _record(profile_id="tzuf"), TAX)
    assert sub.profile_id == "tzuf" and sub.uid == "u"


def test_null_profile_id_means_no_override():
    sub, _ = parse_record("u", _record(profile_id=None), TAX)
    assert sub.profile_id == profile_id_for("u")


# --- parse_record: inactive -----------------------------------------------------------------


def test_inactive_record_is_skipped_silently():
    assert parse_record("u", _record(active=False), TAX) == (None, [])


def test_inactive_record_is_not_validated():
    assert parse_record("u", {"active": False, "email": "nope", "topics": []}, TAX) == (None, [])


# --- updated_at and inactive records --------------------------------------------------------


@pytest.mark.parametrize("value, expected", [
    (..., None),
    (None, None),
    (datetime(2026, 10, 20, 12, 0, tzinfo=timezone(timedelta(hours=3))), datetime(2026, 10, 20, 9, 0, tzinfo=UTC)),
    ("2026-10-20T09:00:00Z", datetime(2026, 10, 20, 9, 0, tzinfo=UTC)),
])
def test_updated_at(value, expected):
    sub, warnings = parse_record("u", _record(updated_at=value), TAX)
    assert sub.updated_at == expected and warnings == []


@pytest.mark.parametrize("value, reason", [
    ("yesterday", "updated_at is not an ISO-8601 timestamp with a UTC offset"),
    ("2026-10-20T09:00:00", "updated_at has no UTC offset"),
    (datetime(2026, 10, 20, 9, 0), "updated_at has no UTC offset"),
    (12345, "updated_at must be a timestamp"),
    (SECRET, "updated_at is not an ISO-8601 timestamp with a UTC offset"),
])
def test_a_bad_updated_at_is_a_problem_line_and_the_subscriber_stays(value, reason):
    result = parse_records([("u1", _record(updated_at=value))], TAX)
    assert [(s.uid, s.updated_at) for s in result.subscribers] == [("u1", None)]
    assert result.problems == (f"subscriber u1: {reason} (ignored)",)
    assert "secret" not in repr(result).lower()


def test_subscriber_validates_updated_at():
    with pytest.raises(ValueError, match="updated_at"):
        _sub(updated_at=datetime(2026, 10, 1))
    sub = _sub(updated_at=datetime(2026, 10, 1, 12, 0, tzinfo=timezone(timedelta(hours=3))))
    assert sub.updated_at == datetime(2026, 10, 1, 9, 0, tzinfo=UTC) and sub.updated_at.tzinfo is UTC
    assert _sub().updated_at is None


def test_inactive_records_are_kept_apart_and_never_validated():
    result = parse_records([
        ("on", _record()),
        ("off", _record(email="Gone@Example.org ", active=False, updated_at="2026-10-21T10:00:00+03:00")),
        ("off-old", {"active": False, "email": "nope", "topics": []}),  # from before updated_at; no address
        ("off-bad", _record(email="b@example.org", active=False, updated_at="soon")),
    ], TAX)
    assert [s.uid for s in result.subscribers] == ["on"]  # only active records are ever sent to
    assert result.inactive == (
        InactiveRecord("off", "Gone@Example.org", datetime(2026, 10, 21, 7, 0, tzinfo=UTC)),
        InactiveRecord("off-old", None, None),
        InactiveRecord("off-bad", "b@example.org", None),
    )
    assert result.problems == (
        "subscriber off-bad: updated_at is not an ISO-8601 timestamp with a UTC offset (ignored)",)
    assert "example.org" not in repr(result)


def test_inactive_records_do_not_count_as_duplicates():
    result = parse_records([("a", _record()), ("b", _record(active=False))], TAX)  # same address
    assert [s.uid for s in result.subscribers] == ["a"] and result.problems == ()
    assert [r.uid for r in result.inactive] == ["b"]


# --- changes_since --------------------------------------------------------------------------

CUT = datetime(2026, 10, 18, 4, 10, tzinfo=UTC)
BEFORE, AFTER = CUT - timedelta(days=3), CUT + timedelta(hours=5)


def test_changes_since_finds_new_updated_and_cancelled_oldest_first():
    subs = (
        _sub("old", "old@example.com", BEFORE),  # untouched, no updated_at
        _sub("same", "same@example.com", BEFORE, updated_at=BEFORE + timedelta(hours=1)),  # edited before
        _sub("edit", "edit@example.com", BEFORE, updated_at=AFTER + timedelta(hours=2), cadence="weekly",
             choices=("alpha", "beta-one")),
        _sub("new", "new@example.com", AFTER),
        _sub("new-edit", "ne@example.com", AFTER + timedelta(minutes=1), updated_at=AFTER + timedelta(hours=3)),
    )
    inactive = (
        InactiveRecord("bye", "bye@example.com", AFTER + timedelta(hours=1)),
        InactiveRecord("bye-old", "bo@example.com", BEFORE),  # cancelled before the cut-off
        InactiveRecord("bye-legacy", "bl@example.com", None),  # no updated_at: never listed
        InactiveRecord("bye-noaddr", None, AFTER + timedelta(hours=4)),
    )
    changes = changes_since(LoadResult(subs, inactive=inactive), CUT)
    assert [(c.kind, c.uid, c.email) for c in changes] == [
        ("new", "new", "new@example.com"),
        ("new", "new-edit", "ne@example.com"),  # created after the cut-off: new, whatever updated_at says
        ("cancelled", "bye", "bye@example.com"),
        ("updated", "edit", "edit@example.com"),
        ("cancelled", "bye-noaddr", None),
    ]
    new, _, bye, edit, _ = changes
    assert new.at == AFTER and (new.cadence, new.lang, new.topics) == ("daily", "en", ("alpha-one",))
    assert edit.at == AFTER + timedelta(hours=2) and (edit.cadence, edit.topics) == ("weekly", ("alpha", "beta-one"))
    assert (bye.cadence, bye.lang, bye.topics) == (None, None, ())
    assert "example.com" not in repr(changes)


def test_changes_since_the_cutoff_itself_is_not_after_it():
    subs = (_sub("a", "a@example.com", CUT), _sub("b", "b@example.com", BEFORE, updated_at=CUT))
    assert changes_since(LoadResult(subs, inactive=(InactiveRecord("c", None, CUT),)), CUT) == ()
    assert changes_since(LoadResult(()), CUT) == ()


def test_changes_since_needs_an_aware_cutoff():
    with pytest.raises(ValueError, match="timezone-aware"):
        changes_since(LoadResult(()), datetime(2026, 10, 18))


# --- parse_record: malformed ----------------------------------------------------------------

MALFORMED = {
    "active missing": (dict(active=...), "active is missing"),
    "active null": (dict(active=None), "active is missing"),
    "active a string": (dict(active="true"), "active must be"),
    "email missing": (dict(email=...), "email"),
    "email null": (dict(email=None), "email"),
    "email not a string": (dict(email=42), "email"),
    "email no at": (dict(email="dana.example.com"), "email"),
    "email two ats": (dict(email="a@@example.com"), "email"),
    "email with space": (dict(email="da na@example.com"), "email"),
    "email list": (dict(email="a@example.com, b@example.com"), "email"),
    "email blank": (dict(email="   "), "email"),
    "cadence missing": (dict(cadence=...), "cadence"),
    "cadence unknown": (dict(cadence="hourly"), "cadence"),
    "cadence wrong case": (dict(cadence="Daily"), "cadence"),
    "cadence not a string": (dict(cadence=["daily"]), "cadence"),
    "lang unknown": (dict(lang="fr"), "lang must be one of en, he"),
    "lang wrong case": (dict(lang="HE"), "lang must be one of en, he"),
    "lang blank": (dict(lang=""), "lang must be one of en, he"),
    "lang not a string": (dict(lang=["he"]), "lang must be one of en, he"),
    "topics missing": (dict(topics=...), "topics is missing"),
    "topics empty": (dict(topics=[]), "topics is empty"),
    "topics a string": (dict(topics="alpha"), "topics must be a list"),
    "topics a mapping": (dict(topics={"alpha": True}), "topics must be a list"),
    "topics all unknown": (dict(topics=["zeta", "eta"]), r"no known topics \(unknown ids: 'zeta', 'eta'\)"),
    "topics only other": (dict(topics=["other"]), "no known topics"),
    "topics not strings": (dict(topics=[None, 3]), "no known topics"),
    "created_at missing": (dict(created_at=...), "created_at is missing"),
    "created_at naive datetime": (dict(created_at=datetime(2026, 9, 1, 8, 0)), "UTC offset"),
    "created_at naive string": (dict(created_at="2026-09-01T08:00:00"), "UTC offset"),
    "created_at date only": (dict(created_at="2026-09-01"), "UTC offset"),
    "created_at a date": (dict(created_at=date(2026, 9, 1)), "must be a timestamp"),
    "created_at garbage": (dict(created_at="yesterday"), "ISO-8601"),
    "created_at a number": (dict(created_at=1788249600), "must be a timestamp"),
    "profile_id upper case": (dict(profile_id="Tzuf"), "profile_id"),
    "profile_id empty": (dict(profile_id=""), "profile_id"),
    "profile_id leading dash": (dict(profile_id="-tzuf"), "profile_id"),
    "profile_id not a string": (dict(profile_id=5), "profile_id"),
}


@pytest.mark.parametrize("over,pattern", MALFORMED.values(), ids=MALFORMED.keys())
def test_malformed_record_raises_value_error(over, pattern):
    with pytest.raises(ValueError, match=pattern):
        parse_record("u", _record(**over), TAX)


@pytest.mark.parametrize("data", [None, "x", ["a"], 3])
def test_record_must_be_a_mapping(data):
    with pytest.raises(ValueError, match="record must be a mapping"):
        parse_record("u", data, TAX)


@pytest.mark.parametrize("uid", ["", "  ", None])
def test_uid_must_not_be_empty(uid):
    with pytest.raises(ValueError, match="uid"):
        parse_record(uid, _record(), TAX)


# --- parse_record: topics -------------------------------------------------------------------


def test_unknown_topics_next_to_known_ones_are_a_warning():
    sub, warnings = parse_record("u", _record(topics=["zeta", "alpha-one", "other", "zeta"]), TAX)
    assert sub.topics == {"alpha-one"} and sub.choices == ("alpha-one",)
    assert warnings == ["unknown topic ids ignored: 'zeta', 'other'"]


def test_group_id_expands_to_its_sub_topics_but_stays_a_choice():
    sub, warnings = parse_record("u", _record(topics=["alpha"]), TAX)
    assert sub.topics == {"alpha-one", "alpha-two"}
    assert sub.choices == ("alpha",)
    assert warnings == []


def test_mixed_choices_keep_their_order_and_drop_duplicates():
    sub, _ = parse_record("u", _record(topics=["beta-one", "alpha", "beta-one", "alpha-one"]), TAX)
    assert sub.topics == {"alpha-one", "alpha-two", "beta-one"}
    assert sub.choices == ("beta-one", "alpha", "alpha-one")


def test_retired_id_is_mapped_and_kept_as_chosen():
    sub, warnings = parse_record("u", _record(topics=["old-alpha", "old-one"]), TAX)
    assert sub.topics == {"alpha-one", "alpha-two", "beta-one"}
    assert sub.choices == ("old-alpha", "old-one")
    assert warnings == []
    assert TAX.summarize(sub.choices) == ["Alpha", "Beta"]


def test_non_string_topic_ids_are_unknown():
    sub, warnings = parse_record("u", _record(topics=[None, "beta", 7]), TAX)
    assert sub.topics == {"beta-one"}
    assert warnings == ["unknown topic ids ignored: 'None', '7'"]


# --- parse_record: source filter groups (e.g. github) ---------------------------------------

FTAX = Taxonomy(
    version=1,
    guidance="g",
    groups=(*TAX.groups[:2], Group("code", "Code updates", "קוד", (), include_source="gh-x"), TAX.groups[2]),
    retired={**TAX.retired, "old-code": "code"},
)


def test_a_source_filter_choice_lets_its_source_through():
    sub, warnings = parse_record("u", _record(topics=["alpha-one", "code"]), FTAX)
    assert warnings == []
    assert sub.topics == {"alpha-one"}  # selects no sub-topic of its own
    assert sub.choices == ("alpha-one", "code")  # kept for the footer
    assert sub.sources == {"gh-x"}
    assert FTAX.summarize(sub.choices) == ["Alpha-One", "Code updates"]


def test_without_the_filter_choice_no_source_is_let_through():
    sub, _ = parse_record("u", _record(topics=["alpha", "beta-one"]), FTAX)
    assert sub.sources == frozenset()


def test_a_retired_id_of_a_filter_group_is_mapped():
    sub, _ = parse_record("u", _record(topics=["old-code", "beta"]), FTAX)
    assert sub.choices == ("old-code", "beta") and sub.sources == {"gh-x"} and sub.topics == {"beta-one"}


@pytest.mark.parametrize("topics, extra", [
    (["code"], ""),
    (["code", "code"], ""),
    (["old-code", "code"], ""),
    (["code", "zeta", "other"], "; unknown ids: 'zeta', 'other'"),
])
def test_only_source_filters_is_no_subject(topics, extra):
    shown = ", ".join(repr(t) for t in dict.fromkeys(topics) if t in ("code", "old-code"))
    with pytest.raises(ValueError) as e:
        parse_record("u", _record(email=SECRET, topics=topics), FTAX)
    assert str(e.value) == f"no subject topics chosen (only source filters: {shown}{extra})"
    assert "secret" not in str(e.value)
    result = parse_records([("u", _record(email=SECRET, topics=topics))], FTAX)
    assert result.subscribers == ()
    assert result.problems == (f"subscriber u: {e.value}",)


def test_real_github_choice(real):
    sub, warnings = parse_record("u", _record(topics=["cloud", "github"]), real)
    assert warnings == [] and sub.topics == {"cloud"} and sub.sources == {"gh-sassoftware"}
    assert sub.choices == ("cloud", "github")
    sub, _ = parse_record("u", _record(topics=["cloud"]), real)
    assert sub.sources == frozenset()
    with pytest.raises(ValueError, match="no subject topics chosen"):
        parse_record("u", _record(topics=["github"]), real)


def test_subscriber_sources_default_and_type():
    assert _sub().sources == frozenset()
    s = Subscriber(profile_id="p", uid="u", email="a@example.com", topics=frozenset({"alpha-one"}),
                   choices=("alpha-one",), cadence="daily", created_at=datetime(2026, 9, 1, tzinfo=UTC),
                   sources={"gh-x"})  # type: ignore[arg-type]
    assert s.sources == frozenset({"gh-x"}) and isinstance(s.sources, frozenset)
    with pytest.raises(TypeError, match="sources"):
        Subscriber(profile_id="p", uid="u", email="a@example.com", topics=frozenset({"alpha-one"}),
                   choices=("alpha-one",), cadence="daily", created_at=datetime(2026, 9, 1, tzinfo=UTC),
                   sources="gh-x")  # type: ignore[arg-type]


def test_long_and_many_unknown_ids_are_shortened():
    topics = ["x" * 100] + [f"bad{i}" for i in range(6)] + ["beta"]
    _, warnings = parse_record("u", _record(topics=topics), TAX)
    assert warnings == [f"unknown topic ids ignored: '{'x' * 40}...', 'bad0', 'bad1', 'bad2', 'bad3', +2 more"]


# --- parse_record: created_at ---------------------------------------------------------------


def test_created_at_aware_datetime_becomes_utc():
    tz = timezone(timedelta(hours=3))
    sub, _ = parse_record("u", _record(created_at=datetime(2026, 9, 1, 11, 0, tzinfo=tz)), TAX)
    assert sub.created_at == datetime(2026, 9, 1, 8, 0, tzinfo=UTC)
    assert sub.created_at.utcoffset() == timedelta(0)


@pytest.mark.parametrize("text", [
    "2026-09-01T08:00:00Z",
    "2026-09-01T08:00:00+00:00",
    "2026-09-01T11:00:00+03:00",
    " 2026-09-01T11:00:00+03:00 ",
    "2026-09-01T11:00:00.000+03:00",
])
def test_created_at_iso_string_with_offset(text):
    sub, _ = parse_record("u", _record(created_at=text), TAX)
    assert sub.created_at == datetime(2026, 9, 1, 8, 0, tzinfo=UTC)


# --- no email leaks -------------------------------------------------------------------------

LEAKY = {
    "valid email, bad cadence": dict(email=SECRET, cadence="hourly"),
    "valid email, no topics": dict(email=SECRET, topics=[]),
    "valid email, unknown topics": dict(email=SECRET, topics=["zeta"]),
    "valid email, naive created_at": dict(email=SECRET, created_at=datetime(2026, 9, 1)),
    "valid email, garbage created_at": dict(email=SECRET, created_at="not a date"),
    "valid email, bad profile_id": dict(email=SECRET, profile_id="BAD"),
    "valid email, active missing": dict(email=SECRET, active=...),
    "address as a topic id": dict(topics=[SECRET]),
    "address as a topic id next to a known one": dict(topics=[SECRET, "alpha"]),
    "address as the cadence": dict(cadence=SECRET),
    "address as the profile_id": dict(profile_id=SECRET),
    "address as the created_at": dict(created_at=SECRET),
    "address twice": dict(email=SECRET + "," + SECRET),
    "invalid address": dict(email="secret.person@@example.com"),
    "invalid address, spaces": dict(email="secret person@example.com"),
}


@pytest.mark.parametrize("over", LEAKY.values(), ids=LEAKY.keys())
def test_no_email_in_exceptions_or_problem_lines(over):
    data = _record(**over)
    local_part = "secret.person"
    try:
        sub, warnings = parse_record("uid-9", data, TAX)
    except ValueError as e:
        assert local_part not in str(e) and local_part not in repr(e)
    else:
        assert all(local_part not in w for w in warnings)
        assert local_part not in repr(sub) and local_part not in str(sub)
    result = parse_records([("uid-9", data)], TAX)
    assert all(local_part not in p for p in result.problems)
    assert local_part not in repr(result)
    assert result.error is None


def test_no_email_in_finalize_problems():
    a = _sub("u1", SECRET, datetime(2026, 9, 1, tzinfo=UTC))
    b = _sub("u2", SECRET.upper(), datetime(2026, 9, 2, tzinfo=UTC))
    result = finalize([b, a], ["subscriber u3: bad"])
    assert result.problems
    assert all("secret" not in p.lower() for p in result.problems)
    assert "secret" not in repr(result).lower()


def test_no_email_in_file_errors(tmp_path):
    p = tmp_path / "subs.yaml"
    p.write_text(f"subscribers:\n  u1: {{email: {SECRET}\n  u2: [\n", encoding="utf-8")
    result = FileSubscribers(p).load(TAX)
    assert result.error and "invalid YAML" in result.error
    assert "secret" not in result.error.lower()


def test_unexpected_errors_do_not_leak_record_content():
    class Boom(Mapping):
        def __getitem__(self, key):
            raise KeyError(key)

        def __iter__(self):
            return iter(())

        def __len__(self):
            return 0

        def get(self, key, default=None):
            raise RuntimeError(f"cannot read {SECRET}")

    result = parse_records([("uid-boom", Boom()), ("uid-ok", _record())], TAX)
    assert result.problems == ("subscriber uid-boom: could not be read (RuntimeError)",)
    assert [s.uid for s in result.subscribers] == ["uid-ok"]


# --- finalize -------------------------------------------------------------------------------


def test_finalize_orders_by_created_at_then_uid():
    t0 = datetime(2026, 9, 1, tzinfo=UTC)
    subs = [
        _sub("c", "c@example.com", t0 + timedelta(days=2)),
        _sub("b", "b@example.com", t0),
        _sub("a", "a@example.com", t0),
        _sub("d", "d@example.com", t0 - timedelta(days=1)),
    ]
    result = finalize(subs, [])
    assert [s.uid for s in result.subscribers] == ["d", "a", "b", "c"]
    assert result.problems == () and result.error is None


def test_finalize_dedupes_by_lowercase_email_keeping_the_oldest():
    old = _sub("old", "Dana@Example.com", datetime(2026, 9, 1, tzinfo=UTC))
    new = _sub("new", "dana@example.COM", datetime(2026, 9, 5, tzinfo=UTC))
    other = _sub("other", "someone@example.org", datetime(2026, 9, 3, tzinfo=UTC))
    result = finalize([new, other, old], [])
    assert [s.uid for s in result.subscribers] == ["old", "other"]
    assert result.problems == ("subscriber new: skipped, same email as the older subscriber old",)


def test_finalize_three_way_email_duplicate():
    t0 = datetime(2026, 9, 1, tzinfo=UTC)
    subs = [_sub(f"u{i}", "x@example.com", t0 + timedelta(days=i)) for i in (2, 0, 1)]
    result = finalize(subs, [])
    assert [s.uid for s in result.subscribers] == ["u0"]
    assert result.problems == (
        "subscriber u1: skipped, same email as the older subscriber u0",
        "subscriber u2: skipped, same email as the older subscriber u0",
    )


def test_finalize_dedupes_profile_id_keeping_the_oldest():
    old = _sub("old", "a@example.com", datetime(2026, 9, 1, tzinfo=UTC), profile_id="tzuf")
    new = _sub("new", "b@example.com", datetime(2026, 9, 2, tzinfo=UTC), profile_id="tzuf")
    result = finalize([new, old], [])
    assert [s.uid for s in result.subscribers] == ["old"]
    assert result.problems == (
        "subscriber new: skipped, profile_id 'tzuf' is already used by the older subscriber old",
    )


def test_finalize_keeps_earlier_problems_first():
    a = _sub("a", "a@example.com", datetime(2026, 9, 1, tzinfo=UTC))
    b = _sub("b", "A@example.com", datetime(2026, 9, 2, tzinfo=UTC))
    result = finalize(iter([a, b]), iter(["subscriber z: bad", "subscriber y: worse"]))
    assert result.problems[:2] == ("subscriber z: bad", "subscriber y: worse")
    assert len(result.problems) == 3


def test_finalize_empty():
    assert finalize([], []) == LoadResult((), (), None)


# --- parse_records --------------------------------------------------------------------------


def test_parse_records_prefixes_problems_with_the_uid():
    result = parse_records(
        [
            ("good", _record(topics=["alpha", "zeta"])),
            ("off", _record(active=False)),
            ("bad", _record(cadence="hourly")),
            ("worse", None),
        ],
        TAX,
    )
    assert [s.uid for s in result.subscribers] == ["good"]
    assert result.problems == (
        "subscriber good: unknown topic ids ignored: 'zeta'",
        "subscriber bad: cadence must be one of daily, weekly, monthly",
        "subscriber worse: record must be a mapping",
    )


def test_parse_records_dedupes_across_records():
    result = parse_records(
        [
            ("b", _record(email="Same@Example.com", created_at=datetime(2026, 9, 2, tzinfo=UTC))),
            ("a", _record(email="same@example.com", created_at=datetime(2026, 9, 1, tzinfo=UTC))),
        ],
        TAX,
    )
    assert [s.uid for s in result.subscribers] == ["a"]
    assert result.problems == ("subscriber b: skipped, same email as the older subscriber a",)


# --- FileSubscribers ------------------------------------------------------------------------


def test_file_subscribers_fixture(real):
    result = FileSubscribers(FIXTURE).load(real)
    assert result.error is None
    assert result.problems == ("subscriber uid-malformed-1: email is missing or not a valid address",)
    # oldest first; the inactive and the malformed record are not there
    assert [s.uid for s in result.subscribers] == ["uid-override-1", "uid-daily-1", "uid-weekly-1", "uid-monthly-1"]
    override, daily, weekly, monthly = result.subscribers

    assert override.profile_id == "tzuf"
    assert override.topics == {"agent-frameworks", "sas-ram"}
    assert override.email == "admin-owner@example.com"

    assert daily.profile_id == profile_id_for("uid-daily-1")
    assert daily.cadence == "daily"
    assert daily.choices == ("ai-agents", "cloud")
    assert daily.topics == {"sas-ram", "agent-frameworks", "genai-llms", "cloud"}
    assert daily.created_at == datetime(2026, 9, 1, 8, 0, tzinfo=UTC)

    assert weekly.cadence == "weekly"
    assert weekly.email == "Noam.Levi@Example.org"
    assert weekly.created_at == datetime(2026, 9, 3, 7, 30, tzinfo=UTC)  # "+03:00" string
    assert weekly.topics >= {"platform-releases", "visual-analytics", "sas-language"}

    assert monthly.cadence == "monthly"
    assert monthly.email == "ron@example.com"  # surrounding spaces stripped
    assert monthly.topics == {"fraud-risk-compliance"}
    assert monthly.lang == "he"
    assert {s.lang for s in (override, daily, weekly)} == {"en"}  # no lang in the record

    assert weekly.updated_at == datetime(2026, 10, 16, 9, 0, tzinfo=UTC)
    assert {s.updated_at for s in (override, daily, monthly)} == {None}  # from before updated_at
    assert result.inactive == (InactiveRecord("uid-inactive-1", "gone@example.org",
                                              datetime(2026, 10, 17, 18, 30, tzinfo=UTC)),)

    assert all(s.profile_id != ADMIN_PROFILE_ID for s in result.subscribers)
    assert "example" not in repr(result)


def test_file_subscribers_empty_subscribers_key(tmp_path):
    p = tmp_path / "s.yaml"
    for text in ("subscribers:\n", "subscribers: {}\n"):
        p.write_text(text, encoding="utf-8")
        assert FileSubscribers(p).load(TAX) == LoadResult((), (), None)


def test_file_subscribers_missing_file(tmp_path):
    result = FileSubscribers(tmp_path / "nope.yaml").load(TAX)
    assert result.subscribers == () and result.problems == ()
    assert result.error and "cannot read" in result.error and "nope.yaml" in result.error


def test_file_subscribers_directory_is_unreadable(tmp_path):
    result = FileSubscribers(tmp_path).load(TAX)
    assert result.subscribers == () and result.error and "cannot read" in result.error


def test_file_subscribers_not_utf8(tmp_path):
    p = tmp_path / "s.yaml"
    p.write_bytes(b"subscribers: \xff\xfe\n")
    result = FileSubscribers(p).load(TAX)
    assert result.subscribers == () and result.error and "UTF-8" in result.error


@pytest.mark.parametrize("text,pattern", [
    ("subscribers: [unclosed\n", "invalid YAML"),
    ("", "top level"),
    ("- a\n- b\n", "top level"),
    ("something: else\n", "top level"),
    ("subscribers:\n  - a\n", "must be a mapping"),
    ("subscribers: text\n", "must be a mapping"),
])
def test_file_subscribers_invalid_file(tmp_path, text, pattern):
    p = tmp_path / "s.yaml"
    p.write_text(text, encoding="utf-8")
    result = FileSubscribers(p).load(TAX)
    assert result == LoadResult((), (), result.error)
    assert result.error and pattern in result.error


def test_file_subscribers_one_bad_record_does_not_stop_the_others(tmp_path):
    p = tmp_path / "s.yaml"
    p.write_text(
        "subscribers:\n"
        "  u1: {email: a@example.com, topics: [alpha, zeta], cadence: daily,\n"
        "       created_at: 2026-09-01T00:00:00Z, active: true}\n"
        "  u2: not a mapping\n"
        "  u3: {email: b@example.com, topics: [beta], cadence: weekly,\n"
        "       created_at: 2026-09-01T00:00:00, active: true}\n"
        "  4: {email: c@example.com, topics: [beta], cadence: weekly,\n"
        "      created_at: 2026-09-02T00:00:00Z, active: true}\n",
        encoding="utf-8",
    )
    result = FileSubscribers(p).load(TAX)
    assert [s.uid for s in result.subscribers] == ["u1", "4"]  # a numeric key is a uid too
    assert result.problems == (
        "subscriber u1: unknown topic ids ignored: 'zeta'",
        "subscriber u2: record must be a mapping",
        "subscriber u3: created_at has no UTC offset",
    )
    assert result.error is None


def test_a_bad_lang_is_a_record_problem():
    result = parse_records([("he", _record(lang="he")), ("fr", _record(lang="fr", email="b@example.com"))], TAX)
    assert [(s.uid, s.lang) for s in result.subscribers] == [("he", "he")]
    assert result.problems == ("subscriber fr: lang must be one of en, he",)
