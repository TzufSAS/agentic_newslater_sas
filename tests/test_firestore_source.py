"""The Firestore subscriber source: REST pages -> decoded documents -> LoadResult. No network."""
import json
import logging
import math
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import google.auth
import pytest
from google.auth.exceptions import DefaultCredentialsError, RefreshError
from google.oauth2 import service_account

import digest.firestore_source as fs
from digest.firestore_source import (
    DATASTORE_SCOPE,
    DEFAULT_PROJECT_ID,
    NO_CREDENTIALS,
    FirestoreSubscribers,
    SubscriberSourceConfigError,
    decode_fields,
)
from digest.subscribers import LoadResult
from digest.topics import load_taxonomy

REPO = Path(__file__).parent.parent
TAXONOMY = load_taxonomy(REPO / "topics.yaml")
PROJECT = "demo-project-123"
EMAIL = "dana.secret@example.com"
OTHER_EMAIL = "lee.secret@example.com"
TOKEN = "ya29.fake-access-token-SECRET"
KEY_MARKER = "PRIVATE-KEY-MARKER-SECRET"
DOCS = f"projects/{PROJECT}/databases/(default)/documents/subscribers"


class NetworkAttempt(BaseException):
    """BaseException so that the source's own `except Exception` cannot swallow it."""


@pytest.fixture(autouse=True)
def _no_network_no_real_credentials(monkeypatch):
    import requests

    def attempt(*a, **k):
        raise NetworkAttempt("a test tried to use the network")

    monkeypatch.setattr(requests.Session, "request", attempt)
    monkeypatch.setattr(google.auth, "default", attempt)


# --- fakes ------------------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status=200, body=None, *, bad_json=False):
        self.status_code = status
        self._body = body
        self._bad_json = bad_json

    def json(self):
        if self._bad_json:
            raise ValueError(f"Expecting value: {EMAIL} {TOKEN}")
        return self._body


class FakeSession:
    """Answers `get` calls in order (an Exception instance is raised); records every call."""

    def __init__(self, *responses, repeat=False):
        self.responses = list(responses)
        self.repeat = repeat
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {}), "headers": dict(headers or {}), "timeout": timeout})
        item = self.responses[0] if self.repeat else self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeCreds:
    def __init__(self, token=TOKEN, fail=None):
        self._token = token
        self.fail = fail
        self.token = None
        self.valid = False
        self.refreshes = 0

    def refresh(self, request):
        self.refreshes += 1
        if self.fail is not None:
            raise self.fail
        self.token, self.valid = self._token, True


def page(*docs, next_token=None):
    body = {"documents": list(docs)} if docs else {}
    if next_token:
        body["nextPageToken"] = next_token
    return FakeResponse(200, body)


def doc(uid, *, email=EMAIL, topics=("cloud",), cadence="daily", created="2026-09-01T08:00:00Z",
        active=True, extra=None, drop=()):
    fields = {
        "email": {"stringValue": email},
        "topics": {"arrayValue": {"values": [{"stringValue": t} for t in topics]}},
        "cadence": {"stringValue": cadence},
        "created_at": {"timestampValue": created},
        "active": {"booleanValue": active},
        **(extra or {}),
    }
    for key in drop:
        fields.pop(key)
    return {"name": f"{DOCS}/{uid}", "fields": fields,
            "createTime": "2026-09-01T08:00:00.1Z", "updateTime": "2026-09-01T08:00:00.1Z"}


def source(session, creds=None, **kw):
    return FirestoreSubscribers(PROJECT, credentials=creds or FakeCreds(), session=session, **kw)


def assert_clean(text):
    for secret in (EMAIL, OTHER_EMAIL, TOKEN, KEY_MARKER):
        assert secret not in text


# --- decoding ---------------------------------------------------------------------------------


def test_decode_every_value_kind():
    problems = []
    got = decode_fields({
        "s": {"stringValue": "hello"},
        "empty": {"stringValue": ""},
        "t": {"booleanValue": True},
        "f": {"booleanValue": False},
        "i": {"integerValue": "42"},
        "neg": {"integerValue": "-9007199254740993"},
        "d": {"doubleValue": 1.5},
        "nan": {"doubleValue": "NaN"},
        "ts": {"timestampValue": "2026-09-01T08:00:00Z"},
        "n": {"nullValue": None},
        "arr": {"arrayValue": {"values": [{"stringValue": "a"}, {"integerValue": "2"}]}},
        "arr0": {"arrayValue": {}},
        "map0": {"mapValue": {}},
        "m": {"mapValue": {"fields": {
            "x": {"stringValue": "y"},
            "deep": {"mapValue": {"fields": {"list": {"arrayValue": {"values": [{"booleanValue": True}]}}}}},
        }}},
    }, problems)
    assert problems == []
    assert math.isnan(got.pop("nan"))
    assert got == {
        "s": "hello", "empty": "", "t": True, "f": False, "i": 42, "neg": -9007199254740993, "d": 1.5,
        "ts": datetime(2026, 9, 1, 8, 0, tzinfo=UTC), "n": None,
        "arr": ["a", 2], "arr0": [], "map0": {},
        "m": {"x": "y", "deep": {"list": [True]}},
    }
    assert isinstance(got["i"], int) and not isinstance(got["i"], bool)


def test_decode_no_fields_is_an_empty_dict():
    assert decode_fields(None) == {} and decode_fields({}) == {}


@pytest.mark.parametrize("text, expected", [
    ("2026-09-01T08:00:00Z", datetime(2026, 9, 1, 8, 0, tzinfo=UTC)),
    ("2026-09-01T08:00:00.5Z", datetime(2026, 9, 1, 8, 0, 0, 500000, tzinfo=UTC)),
    ("2026-09-01T08:00:00.123456Z", datetime(2026, 9, 1, 8, 0, 0, 123456, tzinfo=UTC)),
    ("2026-09-01T08:00:00.123456789Z", datetime(2026, 9, 1, 8, 0, 0, 123456, tzinfo=UTC)),  # nanoseconds truncated
    ("2026-09-01T08:00:00.999999999Z", datetime(2026, 9, 1, 8, 0, 0, 999999, tzinfo=UTC)),
    ("2026-09-01T10:30:00.25+02:30", datetime(2026, 9, 1, 8, 0, 0, 250000, tzinfo=UTC)),
    ("2026-09-01T06:00:00-02:00", datetime(2026, 9, 1, 8, 0, tzinfo=UTC)),
    ("2026-09-01t08:00:00z", datetime(2026, 9, 1, 8, 0, tzinfo=UTC)),
])
def test_decode_timestamps(text, expected):
    got = decode_fields({"ts": {"timestampValue": text}})["ts"]
    assert got == expected and got.utcoffset() == timedelta(0) and got.tzinfo is not None


@pytest.mark.parametrize("bad", ["", "yesterday", "2026-09-01", "2026-09-01T08:00:00", "2026-13-01T08:00:00Z",
                                 "2026-09-01T08:00:00+99:00", 12345, None])
def test_decode_invalid_timestamp_is_none_and_a_problem(bad):
    problems = []
    assert decode_fields({"created_at": {"timestampValue": bad}}, problems) == {"created_at": None}
    assert problems == ["field 'created_at' has an invalid value (timestampValue)"]


@pytest.mark.parametrize("value, kind", [
    ({"geoPointValue": {"latitude": 1.0, "longitude": 2.0}}, "geoPointValue"),
    ({"referenceValue": f"{DOCS}/x"}, "referenceValue"),
    ({"bytesValue": "c2VjcmV0"}, "bytesValue"),
    ({"somethingNew": 1}, "somethingNew"),
    ({}, "unknown"),
    ("not-a-dict", "unknown"),
])
def test_decode_unknown_kinds_are_none_with_a_problem_naming_the_field_not_the_value(value, kind):
    problems = []
    assert decode_fields({"extra": value}, problems) == {"extra": None}
    assert problems == [f"field 'extra' has an unsupported value type ({kind})"]


def test_decode_problem_paths_for_nested_values_and_odd_names():
    problems = []
    decode_fields({
        "topics": {"arrayValue": {"values": [{"stringValue": "a"}, {"geoPointValue": {}}]}},
        "meta": {"mapValue": {"fields": {"where": {"bytesValue": "x"}}}},
        "a@b.example": {"bytesValue": "x"},
        "n" * 100: {"bytesValue": "x"},
    }, problems)
    assert problems[:2] == ["field 'topics[1]' has an unsupported value type (geoPointValue)",
                            "field 'meta.where' has an unsupported value type (bytesValue)"]
    assert "field '<name with @>' has an unsupported value type (bytesValue)" in problems
    assert f"field '{'n' * 40}...' has an unsupported value type (bytesValue)" in problems
    assert not any("a@b" in p for p in problems)


@pytest.mark.parametrize("value", [
    {"stringValue": 5}, {"booleanValue": "true"}, {"integerValue": "4.5"}, {"integerValue": True},
    {"doubleValue": "lots"}, {"arrayValue": []}, {"arrayValue": {"values": "x"}}, {"mapValue": {"fields": []}},
])
def test_decode_wrongly_typed_values_are_problems_not_exceptions(value):
    problems = []
    assert decode_fields({"x": value}, problems) == {"x": None}
    assert len(problems) == 1 and "field 'x'" in problems[0]


def test_decode_deep_nesting_is_cut_off():
    value = {"stringValue": "leaf"}
    for _ in range(40):
        value = {"arrayValue": {"values": [value]}}
    problems = []
    decode_fields({"deep": value}, problems)  # must neither recurse forever nor raise
    assert problems and "nested too deeply" in problems[0]


# --- loading ----------------------------------------------------------------------------------


def test_load_reads_the_collection_and_sends_the_bearer_token():
    creds = FakeCreds()
    session = FakeSession(page(doc("uidA", created="2026-09-01T08:00:00.123456789Z")))
    result = source(session, creds, timeout=12).load(TAXONOMY)
    assert result.error is None and result.problems == ()
    (sub,) = result.subscribers
    assert (sub.uid, sub.email, sub.cadence, sub.choices) == ("uidA", EMAIL, "daily", ("cloud",))
    assert sub.profile_id.startswith("fb-") and "cloud" in sub.topics
    assert sub.created_at == datetime(2026, 9, 1, 8, 0, 0, 123456, tzinfo=UTC)
    (call,) = session.calls
    assert call["url"] == f"https://firestore.googleapis.com/v1/projects/{PROJECT}/databases/(default)/documents/subscribers"
    assert call["params"] == {"pageSize": 300}
    assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert call["timeout"] == 12
    assert creds.refreshes == 1


def test_a_valid_token_is_not_refreshed_again_and_is_reused_by_the_next_load():
    creds = FakeCreds()
    session = FakeSession(page(doc("uidA")), page(doc("uidA")))
    src = source(session, creds)
    assert src.load(TAXONOMY).error is None and src.load(TAXONOMY).error is None
    assert creds.refreshes == 1 and len(session.calls) == 2


def test_pagination_follows_next_page_token():
    session = FakeSession(
        page(doc("uidA", created="2026-09-02T08:00:00Z"), next_token="tok-2"),
        page(doc("uidB", email=OTHER_EMAIL, created="2026-09-01T08:00:00Z"), next_token="tok-3"),
        page(doc("uidC", email="third@example.com", topics=("sas-ram",), cadence="weekly")),
    )
    result = source(session, page_size=2).load(TAXONOMY)
    assert result.error is None and result.problems == ()
    assert [s.uid for s in result.subscribers] == ["uidB", "uidC", "uidA"]  # by created_at, then uid
    assert [c["params"] for c in session.calls] == [
        {"pageSize": 2},
        {"pageSize": 2, "pageToken": "tok-2"},
        {"pageSize": 2, "pageToken": "tok-3"},
    ]


def test_page_size_is_clamped_to_what_firestore_allows():
    assert FirestoreSubscribers(PROJECT, page_size=100000).page_size == 300
    assert FirestoreSubscribers(PROJECT, page_size=0).page_size == 1


def test_an_empty_collection_is_a_valid_empty_result():
    assert source(FakeSession(FakeResponse(200, {}))).load(TAXONOMY) == LoadResult((), (), None)


def test_a_last_page_without_documents_is_fine():
    session = FakeSession(page(doc("uidA"), next_token="t2"), FakeResponse(200, {}))
    result = source(session).load(TAXONOMY)
    assert [s.uid for s in result.subscribers] == ["uidA"] and result.error is None


def test_uid_is_the_last_path_segment():
    result = source(FakeSession(page(doc("Zk3-uid_9")))).load(TAXONOMY)
    assert result.subscribers[0].uid == "Zk3-uid_9"


def test_admin_profile_id_override_is_used():
    session = FakeSession(page(doc("uidA", extra={"profile_id": {"stringValue": "dana"}})))
    (sub,) = source(session).load(TAXONOMY).subscribers
    assert sub.profile_id == "dana"


def test_a_bad_profile_id_override_is_a_problem_by_uid():
    session = FakeSession(page(doc("uidA", extra={"profile_id": {"stringValue": "Not Valid!"}}), doc("uidB", email=OTHER_EMAIL)))
    result = source(session).load(TAXONOMY)
    assert [s.uid for s in result.subscribers] == ["uidB"]
    assert result.problems == ("subscriber uidA: profile_id must match ^[a-z0-9][a-z0-9_-]*$",)


def test_a_malformed_document_is_a_problem_and_the_others_load():
    session = FakeSession(page(
        doc("badCadence", email=OTHER_EMAIL, cadence="hourly"),
        doc("uidA"),
        doc("noEmail", drop=("email",)),
        doc("noTopics", email="c@example.com", topics=("nonsense",)),
    ))
    result = source(session).load(TAXONOMY)
    assert result.error is None
    assert [s.uid for s in result.subscribers] == ["uidA"]
    assert len(result.problems) == 3
    assert any(p.startswith("subscriber badCadence: cadence must be one of") for p in result.problems)
    assert "subscriber noEmail: email is missing or not a valid address" in result.problems
    assert any(p.startswith("subscriber noTopics: no known topics") for p in result.problems)
    assert_clean(" ".join(result.problems))


def test_lang_is_read_and_a_document_without_it_is_english():
    session = FakeSession(page(
        doc("uidHe", extra={"lang": {"stringValue": "he"}}),
        doc("uidOld", email=OTHER_EMAIL, created="2026-09-02T08:00:00Z"),  # from before Hebrew: no lang
        doc("uidNull", email="n@example.com", created="2026-09-03T08:00:00Z", extra={"lang": {"nullValue": None}}),
        doc("badLang", email="c@example.com", extra={"lang": {"stringValue": "fr"}}),
    ))
    result = source(session).load(TAXONOMY)
    assert [(s.uid, s.lang) for s in result.subscribers] == [("uidHe", "he"), ("uidOld", "en"), ("uidNull", "en")]
    assert result.problems == ("subscriber badLang: lang must be one of en, he",)


def test_an_inactive_document_is_skipped_silently():
    session = FakeSession(page(doc("gone", email=OTHER_EMAIL, active=False), doc("uidA")))
    result = source(session).load(TAXONOMY)
    assert [s.uid for s in result.subscribers] == ["uidA"] and result.problems == ()


def test_updated_at_is_read_and_an_inactive_document_is_kept_for_the_change_list_only():
    session = FakeSession(page(
        doc("edited", extra={"updated_at": {"timestampValue": "2026-10-20T09:15:00.123456789Z"}}),
        doc("gone", email=OTHER_EMAIL, active=False,
            extra={"updated_at": {"timestampValue": "2026-10-21T10:00:00+03:00"}}),
    ))
    result = source(session).load(TAXONOMY)
    (edited,) = result.subscribers  # the inactive one is never a subscriber
    assert edited.updated_at == datetime(2026, 10, 20, 9, 15, 0, 123456, tzinfo=UTC)
    (gone,) = result.inactive
    assert (gone.uid, gone.email, gone.updated_at) == ("gone", OTHER_EMAIL, datetime(2026, 10, 21, 7, 0, tzinfo=UTC))
    assert result.problems == ()
    assert_clean(repr(result))


def test_an_unusable_updated_at_is_a_problem_but_never_drops_the_record():
    bad = doc("uidA", extra={"updated_at": {"timestampValue": "not a time"}})
    off = doc("gone", email=OTHER_EMAIL, active=False, extra={"updated_at": {"stringValue": EMAIL}})
    result = source(FakeSession(page(bad, off))).load(TAXONOMY)
    assert [(s.uid, s.updated_at) for s in result.subscribers] == [("uidA", None)]
    assert [(r.uid, r.updated_at) for r in result.inactive] == [("gone", None)]
    assert result.problems == (
        "subscriber uidA: field 'updated_at' has an invalid value (timestampValue)",
        "subscriber gone: updated_at is not an ISO-8601 timestamp with a UTC offset (ignored)",
    )
    assert_clean(repr(result))


def test_a_document_with_no_fields_is_a_problem():
    session = FakeSession(page({"name": f"{DOCS}/empty"}, doc("uidA")))
    result = source(session).load(TAXONOMY)
    assert [s.uid for s in result.subscribers] == ["uidA"]
    assert result.problems == ("subscriber empty: active is missing",)


def test_a_document_without_a_name_is_skipped_with_a_problem():
    session = FakeSession(page({"fields": {}}, "junk", doc("uidA")))
    result = source(session).load(TAXONOMY)
    assert [s.uid for s in result.subscribers] == ["uidA"]
    assert result.problems == ("a Firestore document without a usable name was skipped",) * 2


def test_an_unsupported_extra_field_is_reported_but_the_subscriber_still_loads():
    extra = {"where": {"geoPointValue": {"latitude": 1.0, "longitude": 2.0}}}
    result = source(FakeSession(page(doc("uidA", extra=extra)))).load(TAXONOMY)
    assert [s.uid for s in result.subscribers] == ["uidA"]
    assert result.problems == ("subscriber uidA: field 'where' has an unsupported value type (geoPointValue)",)


def test_an_undecodable_created_at_is_reported_by_field_and_by_uid():
    bad = doc("uidA", created="not a time")
    result = source(FakeSession(page(bad))).load(TAXONOMY)
    assert result.subscribers == ()
    assert result.problems == ("subscriber uidA: field 'created_at' has an invalid value (timestampValue)",
                               "subscriber uidA: created_at is missing")


def test_duplicate_email_keeps_the_oldest_like_the_file_source():
    session = FakeSession(page(doc("newer", created="2026-09-05T08:00:00Z"), doc("older", created="2026-09-01T08:00:00Z")))
    result = source(session).load(TAXONOMY)
    assert [s.uid for s in result.subscribers] == ["older"]
    assert result.problems == ("subscriber newer: skipped, same email as the older subscriber older",)


# --- failures ---------------------------------------------------------------------------------

LEAKY = {"error": {"code": 403, "message": f"{EMAIL} {TOKEN} {KEY_MARKER}", "status": "PERMISSION_DENIED"}}


@pytest.mark.parametrize("reply, expected", [
    (FakeResponse(403, LEAKY), "Firestore returned HTTP 403 (PERMISSION_DENIED)"),
    (FakeResponse(401, {"error": {"status": "UNAUTHENTICATED", "message": TOKEN}}),
     "Firestore returned HTTP 401 (UNAUTHENTICATED)"),
    (FakeResponse(500, bad_json=True), "Firestore returned HTTP 500"),
    (FakeResponse(503, {"error": {"status": f"{EMAIL} down", "message": "x"}}), "Firestore returned HTTP 503"),
    (FakeResponse(404, {"error": "plain string"}), "Firestore returned HTTP 404"),
    (FakeResponse(429, ["not", "an", "object"]), "Firestore returned HTTP 429"),
    (FakeResponse(200, bad_json=True), "Firestore returned an invalid response (not a JSON object)"),
    (FakeResponse(200, [1, 2]), "Firestore returned an invalid response (not a JSON object)"),
    (FakeResponse(200, {"documents": {"name": "x"}}), "Firestore returned an invalid response (documents is not a list)"),
    (FakeResponse(200, {"documents": [], "nextPageToken": 7}), "Firestore returned an invalid response (bad nextPageToken)"),
    (ConnectionError(f"cannot reach {EMAIL} with {TOKEN}"), "Firestore request failed (ConnectionError)"),
    (TimeoutError(KEY_MARKER), "Firestore request failed (TimeoutError)"),
])
def test_failures_become_a_clean_load_error(reply, expected, caplog):
    caplog.set_level(logging.DEBUG)
    result = source(FakeSession(reply)).load(TAXONOMY)
    assert result == LoadResult((), (), error=expected)
    assert_clean(result.error + caplog.text)


def test_a_failure_on_a_later_page_discards_the_earlier_pages():
    session = FakeSession(page(doc("uidA"), next_token="t2"), FakeResponse(500, {}))
    result = source(session).load(TAXONOMY)
    assert result == LoadResult((), (), error="Firestore returned HTTP 500")


def test_a_runaway_page_chain_is_stopped(monkeypatch):
    monkeypatch.setattr(fs, "MAX_PAGES", 3)
    session = FakeSession(page(doc("uidA"), next_token="again"), repeat=True)
    result = source(session).load(TAXONOMY)
    assert result.subscribers == () and "more than 3 pages" in result.error
    assert len(session.calls) == 3


def test_load_never_raises_even_for_an_unexpected_bug(monkeypatch):
    def boom(self, taxonomy):
        raise RuntimeError(f"bug with {EMAIL}")

    monkeypatch.setattr(FirestoreSubscribers, "_load", boom)
    result = source(FakeSession()).load(TAXONOMY)
    assert result == LoadResult((), (), error="reading the Firestore subscribers failed (RuntimeError)")


def test_the_token_refresh_failing_is_a_clean_error(caplog):
    caplog.set_level(logging.DEBUG)
    creds = FakeCreds(fail=RefreshError(f"invalid_grant {KEY_MARKER} {TOKEN}"))
    session = FakeSession()
    result = source(session, creds).load(TAXONOMY)
    assert result == LoadResult((), (), error="could not get a Google access token (RefreshError)")
    assert session.calls == []  # no request without a token
    assert_clean(caplog.text)


def test_an_empty_token_is_a_clean_error():
    creds = FakeCreds(token="")
    assert source(FakeSession(), creds).load(TAXONOMY).error == "could not get a Google access token (empty token)"


# --- credentials ------------------------------------------------------------------------------


def _service_account_info():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return {
        "type": "service_account", "project_id": PROJECT, "private_key_id": "key-1", "private_key": pem,
        "client_email": f"reader@{PROJECT}.iam.gserviceaccount.com", "client_id": "1",
        "token_uri": "https://oauth2.googleapis.com/token",
    }


@pytest.fixture(scope="module")
def sa_json():
    return json.dumps(_service_account_info())


def test_from_env_with_a_service_account_key(sa_json):
    src = FirestoreSubscribers.from_env({"FIREBASE_SERVICE_ACCOUNT": sa_json})
    assert src.project_id == DEFAULT_PROJECT_ID == "sas-digest-subscribe-699ec"
    creds = src._credentials
    assert isinstance(creds, service_account.Credentials)
    assert creds.service_account_email == f"reader@{PROJECT}.iam.gserviceaccount.com"
    assert creds.scopes == [DATASTORE_SCOPE] == ["https://www.googleapis.com/auth/datastore"]


def test_from_env_service_account_end_to_end_with_the_token_exchange_faked(monkeypatch, sa_json):
    def fake_refresh(self, request):
        self.token = "ya29.from-service-account"
        self.expiry = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)  # google-auth: naive UTC

    monkeypatch.setattr(service_account.Credentials, "refresh", fake_refresh)
    src = FirestoreSubscribers.from_env({"FIREBASE_SERVICE_ACCOUNT": sa_json, "FIREBASE_PROJECT_ID": PROJECT})
    src._session = FakeSession(page(doc("uidA")))
    result = src.load(TAXONOMY)
    assert [s.uid for s in result.subscribers] == ["uidA"]
    assert src._session.calls[0]["headers"]["Authorization"] == "Bearer ya29.from-service-account"
    assert PROJECT in src._session.calls[0]["url"]


def test_from_env_project_id_override_and_blank_means_default():
    assert FirestoreSubscribers.from_env({"FIREBASE_PROJECT_ID": " my-other-proj "}).project_id == "my-other-proj"
    assert FirestoreSubscribers.from_env({"FIREBASE_PROJECT_ID": "  "}).project_id == DEFAULT_PROJECT_ID
    assert FirestoreSubscribers.from_env({}).project_id == DEFAULT_PROJECT_ID


def test_from_env_reads_os_environ_by_default(monkeypatch):
    monkeypatch.setenv("FIREBASE_PROJECT_ID", "from-os-environ")
    assert FirestoreSubscribers.from_env().project_id == "from-os-environ"


@pytest.mark.parametrize("blank", ["", "   \n"])
def test_a_blank_service_account_means_application_default_credentials(blank):
    src = FirestoreSubscribers.from_env({"FIREBASE_SERVICE_ACCOUNT": blank})
    assert src._credentials is None


@pytest.mark.parametrize("raw, message", [
    (f"{{not json {KEY_MARKER}", "FIREBASE_SERVICE_ACCOUNT is not valid JSON"),
    (f'["{KEY_MARKER}"]', "FIREBASE_SERVICE_ACCOUNT must be a JSON object (a service account key)"),
    (json.dumps({"type": "service_account", "private_key": KEY_MARKER, "client_email": "a@b.example"}),
     "FIREBASE_SERVICE_ACCOUNT is not a valid service account key"),
    (json.dumps({"type": "service_account", "note": KEY_MARKER}),
     "FIREBASE_SERVICE_ACCOUNT is not a valid service account key"),
    (json.dumps({"type": "authorized_user", "refresh_token": KEY_MARKER}),
     "FIREBASE_SERVICE_ACCOUNT is not a valid service account key"),
])
def test_an_invalid_service_account_is_a_config_error_that_never_echoes_it(raw, message):
    with pytest.raises(SubscriberSourceConfigError) as ei:
        FirestoreSubscribers.from_env({"FIREBASE_SERVICE_ACCOUNT": raw})
    assert isinstance(ei.value, ValueError)
    assert str(ei.value) == message
    assert KEY_MARKER not in str(ei.value) and KEY_MARKER not in repr(ei.value)
    assert ei.value.__context__ is None or ei.value.__suppress_context__  # no chained library message


@pytest.mark.parametrize("bad", ["", "a", "has/slash", "with space", "../x", "x" * 200, "ünï"])
def test_an_invalid_project_id_is_a_config_error(bad):
    with pytest.raises(SubscriberSourceConfigError) as ei:
        FirestoreSubscribers(bad)
    assert str(ei.value) == "the Firebase project id is not a valid project id"
    with pytest.raises(SubscriberSourceConfigError):
        FirestoreSubscribers.from_env({"FIREBASE_PROJECT_ID": bad or "?"})


def test_application_default_credentials_are_looked_up_at_load_time_and_cached(monkeypatch):
    seen = []
    creds = FakeCreds()

    def default(**kw):
        seen.append(kw)
        return creds, "some-project"

    src = FirestoreSubscribers.from_env({})
    monkeypatch.setattr(google.auth, "default", default)  # after from_env: nothing was looked up there
    assert seen == []
    src._session = FakeSession(page(doc("uidA")), page(doc("uidA")))
    assert src.load(TAXONOMY).error is None and src.load(TAXONOMY).error is None
    assert seen == [{"scopes": [DATASTORE_SCOPE]}]  # once
    assert src._session.calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"


def test_missing_application_default_credentials_is_a_load_error(monkeypatch, caplog):
    def default(**kw):
        raise DefaultCredentialsError(f"Your default credentials were not found {KEY_MARKER}")

    monkeypatch.setattr(google.auth, "default", default)
    session = FakeSession()
    result = FirestoreSubscribers(PROJECT, session=session).load(TAXONOMY)
    assert result == LoadResult((), (), error=NO_CREDENTIALS)
    assert NO_CREDENTIALS == "no Google credentials (set FIREBASE_SERVICE_ACCOUNT or use Workload Identity)"
    assert session.calls == []
    assert KEY_MARKER not in caplog.text and NO_CREDENTIALS in caplog.text


def test_another_failure_looking_up_credentials_is_a_clean_load_error(monkeypatch):
    def default(**kw):
        raise OSError(f"cannot read {KEY_MARKER}")

    monkeypatch.setattr(google.auth, "default", default)
    result = FirestoreSubscribers(PROJECT, session=FakeSession()).load(TAXONOMY)
    assert result == LoadResult((), (), error="Google credentials could not be loaded (OSError)")


# --- plumbing ---------------------------------------------------------------------------------


def test_the_http_session_is_created_lazily_and_reused(monkeypatch):
    import requests

    made = []

    class Lazy(FakeSession):
        def __init__(self):
            super().__init__(page(doc("uidA")), page(doc("uidA")))
            made.append(self)

    monkeypatch.setattr(requests, "Session", Lazy)
    creds = FakeCreds()
    creds.token, creds.valid = TOKEN, True  # already usable: no refresh, which would open its own session
    src = FirestoreSubscribers(PROJECT, credentials=creds)
    assert made == []
    assert src.load(TAXONOMY).error is None and src.load(TAXONOMY).error is None
    assert len(made) == 1 and len(made[0].calls) == 2


def test_importing_the_module_does_not_import_google_auth():
    code = (
        "import sys, digest.firestore_source; "
        "sys.exit(1 if any(m == 'google.auth' or m.startswith('google.auth.') for m in sys.modules) else 0)"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_nothing_secret_reaches_the_logs_on_success_or_failure(caplog, sa_json):
    caplog.set_level(logging.DEBUG)
    ok = source(FakeSession(page(doc("uidA"), doc("uidB", email=OTHER_EMAIL, cadence="never")))).load(TAXONOMY)
    assert len(ok.subscribers) == 1 and len(ok.problems) == 1
    source(FakeSession(FakeResponse(403, LEAKY))).load(TAXONOMY)
    source(FakeSession(ConnectionError(f"{EMAIL} {TOKEN}"))).load(TAXONOMY)
    source(FakeSession(), FakeCreds(fail=RefreshError(TOKEN))).load(TAXONOMY)
    with pytest.raises(SubscriberSourceConfigError):
        FirestoreSubscribers.from_env({"FIREBASE_SERVICE_ACCOUNT": f"{{{KEY_MARKER}"})
    FirestoreSubscribers.from_env({"FIREBASE_SERVICE_ACCOUNT": sa_json})
    assert caplog.records
    assert_clean(caplog.text)
    private_key = json.loads(sa_json)["private_key"]
    assert private_key not in caplog.text and "BEGIN PRIVATE KEY" not in caplog.text
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)
    assert any(r.levelno == logging.WARNING for r in caplog.records)


# --- the CLI factory --------------------------------------------------------------------------


def test_make_subscriber_source_firestore_uses_from_env(monkeypatch, sa_json):
    import digest.cli as cli

    monkeypatch.setenv("FIREBASE_PROJECT_ID", "cli-project-1")
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", sa_json)
    src = cli.make_subscriber_source("  firestore ")
    assert isinstance(src, FirestoreSubscribers) and src.project_id == "cli-project-1"
    assert isinstance(src._credentials, service_account.Credentials)


@pytest.mark.parametrize("env", [
    {"FIREBASE_SERVICE_ACCOUNT": f"{{broken {KEY_MARKER}"},
    {"FIREBASE_SERVICE_ACCOUNT": json.dumps({"type": "service_account", "private_key": KEY_MARKER})},
    {"FIREBASE_PROJECT_ID": f"bad/{KEY_MARKER}"},
])
def test_make_subscriber_source_turns_config_errors_into_cli_config_errors(monkeypatch, env):
    import digest.cli as cli

    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(cli.ConfigError) as ei:
        cli.make_subscriber_source("firestore")
    assert KEY_MARKER not in str(ei.value) and ei.value.__suppress_context__
