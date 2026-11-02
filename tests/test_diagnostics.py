"""digest.diagnostics: the HTTP recorder, scrubbing, error records and errors.json, and the
attempts run_fetcher keeps. No test touches the network: requests are answered at the recorder's
seam (``diagnostics._original_send``) by FakeHttp."""
import http.client
import io
import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta, timezone

import pytest
import requests
import urllib3
from requests.adapters import HTTPAdapter

from digest import diagnostics
from digest.diagnostics import (
    ErrorRecord,
    HttpRecorder,
    build_error_record,
    cap_events,
    is_secret_name,
    read_errors_json,
    redact_url,
    scrub,
    write_errors_json,
)
from digest.sources.base import FETCHERS, FetchResult, RawItem, SourceConfig, run_fetcher

NOW = datetime(2026, 10, 25, 4, 10, tzinfo=UTC)
EVENT_KEYS = {"method", "url", "status", "content_type", "elapsed_s", "bytes", "sample", "error"}
ATTEMPT_KEYS = {"fetcher", "ok", "error", "traceback", "warnings", "duration_s", "http_total", "http"}


class FakeHttp:
    """Canned responses by URL, served where the wrapper calls the real HTTPAdapter.send. The
    responses are built like the real adapter builds them (body not read yet)."""

    def __init__(self):
        self.routes: dict[str, object] = {}
        self.default: object = None
        self.seen: list[tuple[str, str, bool]] = []  # (method, url, stream)
        self.responses: list[requests.Response] = []

    def route(self, url, status=200, body=b"", content_type="text/html; charset=utf-8", headers=None):
        self.routes[url] = (status, body, content_type, headers or {})

    def fail(self, url, exc: BaseException):
        self.routes[url] = exc

    def send(self, adapter, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        self.seen.append((request.method, request.url, stream))
        spec = self.routes.get(request.url, self.default)
        if spec is None:
            raise AssertionError(f"unexpected request: {request.url}")
        if isinstance(spec, BaseException):
            raise spec
        status, body, content_type, headers = spec
        hdrs = {"Content-Type": content_type} if content_type else {}
        hdrs.update(headers)
        raw = urllib3.HTTPResponse(body=io.BytesIO(body), headers=hdrs, status=status,
                                   reason=http.client.responses.get(status, ""), preload_content=False,
                                   decode_content=False)
        resp = adapter.build_response(request, raw)
        self.responses.append(resp)
        return resp


@pytest.fixture
def fake_http(monkeypatch):
    fake = FakeHttp()
    monkeypatch.setattr(diagnostics, "_original_send", fake.send)
    return fake


def get(url, **kw):
    return requests.get(url, timeout=5, **kw)


# ---------------------------------------------------------------- the recorder


def test_the_wrapper_is_installed_once_over_the_real_send():
    original = diagnostics._recording_send._digest_original
    assert HTTPAdapter.send is diagnostics._recording_send
    assert original.__qualname__ == "HTTPAdapter.send" and original.__module__ == "requests.adapters"
    diagnostics.install()
    diagnostics.install()
    assert HTTPAdapter.send is diagnostics._recording_send
    assert diagnostics._original_send is original and diagnostics._recording_send._digest_original is original


def test_records_method_url_status_type_and_sample(fake_http):
    fake_http.route("https://site.test/page", 404, b"<html>gone</html>")
    with HttpRecorder() as rec:
        resp = get("https://site.test/page")
        with pytest.raises(requests.HTTPError):
            resp.raise_for_status()
    (ev,) = rec.events
    assert set(ev) == EVENT_KEYS
    assert (ev["method"], ev["url"], ev["status"], ev["content_type"]) == (
        "GET", "https://site.test/page", 404, "text/html; charset=utf-8")
    assert ev["bytes"] == 17 and ev["sample"] == "<html>gone</html>" and ev["error"] is None
    assert isinstance(ev["elapsed_s"], float) and ev["elapsed_s"] >= 0
    assert resp.text == "<html>gone</html>"  # the caller still gets the whole body


def test_behaviour_is_unchanged_with_and_without_a_recorder(fake_http):
    fake_http.route("https://site.test/a", 200, b"hello")
    adapter = HTTPAdapter()
    req = requests.Request("GET", "https://site.test/a").prepare()
    plain = adapter.send(req)
    assert plain is fake_http.responses[-1] and plain.content == b"hello"
    with HttpRecorder() as rec:
        recorded = adapter.send(req)
        assert recorded is fake_http.responses[-1]  # the very object the real send returned
        assert get("https://site.test/a") is fake_http.responses[-1]
    assert recorded.content == b"hello" and len(rec.events) == 2

    err = requests.ConnectionError("connection refused")
    fake_http.fail("https://site.test/down", err)
    for active in (False, True):
        with HttpRecorder() if active else nullcontext():
            with pytest.raises(requests.ConnectionError) as ei:
                get("https://site.test/down")
        assert ei.value is err


def test_nothing_is_recorded_while_no_recorder_is_active(fake_http):
    fake_http.route("https://site.test/a", 200, b"x")
    get("https://site.test/a")
    with HttpRecorder() as rec:
        pass
    get("https://site.test/a")
    assert rec.events == [] and len(fake_http.seen) == 2


def test_a_failed_request_records_the_exception_and_reraises_it(fake_http):
    err = requests.ConnectTimeout("timed out: https://api.test/x?token=abc123secret&page=2")
    fake_http.fail("https://api.test/x?token=abc123secret&page=2", err)
    with HttpRecorder() as rec:
        with pytest.raises(requests.ConnectTimeout) as ei:
            get("https://api.test/x?token=abc123secret&page=2")
    assert ei.value is err
    (ev,) = rec.events
    assert ev["status"] is None and ev["sample"] is None and ev["bytes"] is None
    assert ev["url"] == "https://api.test/x?token=REDACTED&page=2"
    assert ev["error"] == "ConnectTimeout: timed out: https://api.test/x?token=REDACTED&page=2"
    assert "abc123secret" not in json.dumps(rec.events)


def test_the_sample_is_capped_and_decoded_from_the_first_bytes_only(fake_http, monkeypatch):
    def no_detection(self):
        raise AssertionError("charset detection must not run")

    monkeypatch.setattr(requests.Response, "apparent_encoding", property(no_detection))
    fake_http.route("https://site.test/big", 200, b"a" * 50_000, "application/octet-stream")
    fake_http.route("https://site.test/latin", 200, "café".encode("latin-1"), "text/plain; charset=iso-8859-1")
    fake_http.route("https://site.test/bad", 200, b"ok \xff\xfe end", "application/json")
    fake_http.route("https://site.test/odd", 200, b"plain", "text/plain; charset=no-such-codec")
    with HttpRecorder() as rec:
        for path in ("big", "latin", "bad", "odd"):
            get(f"https://site.test/{path}")
    big, latin, bad, odd = rec.events
    assert big["bytes"] == 50_000 and big["sample"] == "a" * diagnostics.SAMPLE_MAX
    assert latin["sample"] == "café"
    assert bad["sample"] == "ok �� end"  # no charset: utf-8 with replacement
    assert odd["sample"] == "plain"  # unknown codec: utf-8


def test_stream_requests_get_no_body_sample(fake_http):
    fake_http.route("https://site.test/stream", 200, b"streamed body")
    with HttpRecorder() as rec:
        resp = get("https://site.test/stream", stream=True)
        assert resp._content is False  # the wrapper did not read it
        assert resp.content == b"streamed body"
    (ev,) = rec.events
    assert fake_http.seen == [("GET", "https://site.test/stream", True)]
    assert ev["status"] == 200 and ev["sample"] is None and ev["bytes"] is None


def test_redirect_hops_are_recorded_in_order(fake_http):
    fake_http.route("https://old.test/", 302, b"", None, {"Location": "https://new.test/feed"})
    fake_http.route("https://new.test/feed", 200, b"<rss/>", "application/rss+xml")
    with HttpRecorder() as rec:
        assert get("https://old.test/").content == b"<rss/>"
    assert [(e["url"], e["status"], e["sample"]) for e in rec.events] == [
        ("https://old.test/", 302, ""), ("https://new.test/feed", 200, "<rss/>")]


def test_secret_query_params_and_userinfo_are_stripped(fake_http):
    fake_http.default = (200, b"ok", "text/plain", {})
    with HttpRecorder() as rec:
        get("https://bob:hunter2pass@api.test/v1?id=7&access_token=t0k3n&X-Amz-Signature=s1g"
            "&author=me&apiKey=k3y&keyword=sas&sig=abc&client_secret=c5")
    (ev,) = rec.events
    assert ev["url"] == ("https://api.test/v1?id=7&access_token=REDACTED&X-Amz-Signature=REDACTED"
                         "&author=me&apiKey=REDACTED&keyword=sas&sig=REDACTED&client_secret=REDACTED")
    for secret in ("hunter2pass", "bob", "t0k3n", "s1g", "k3y", "c5"):
        assert secret not in ev["url"]


def test_secret_env_values_and_control_characters_are_scrubbed_from_samples(fake_http, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_0123456789abcdef")
    monkeypatch.setenv("GH_TOKEN", "short")  # under MIN_SECRET_LEN: left alone
    body = b"token=ghp_0123456789abcdef\x00\x1b[31m red\x7f\ttab\nline\r\xe2\x80\xaeevil short"
    fake_http.route("https://site.test/echo", 200, body, "text/plain; charset=utf-8")
    with HttpRecorder() as rec:
        get("https://site.test/echo")
    (ev,) = rec.events
    assert ev["sample"] == "token=[REDACTED:GITHUB_TOKEN][31m red\ttab\nlineevil short"


def test_nested_and_sequential_recorders_do_not_leak(fake_http):
    fake_http.default = (200, b"x", "text/plain", {})
    with HttpRecorder("outer") as outer:
        get("https://site.test/1")
        with HttpRecorder("inner") as inner:
            get("https://site.test/2")
        get("https://site.test/3")
    with HttpRecorder() as later:
        get("https://site.test/4")

    def urls(rec):
        return [e["url"].rsplit("/", 1)[1] for e in rec.events]

    assert urls(outer) == ["1", "2", "3"] and urls(inner) == ["2"] and urls(later) == ["4"]
    assert outer.children == [inner] and inner.children == [] and later.children == []
    assert inner.label == "inner"


def test_keep_bodies_is_inherited_by_children_and_capped(fake_http, monkeypatch):
    monkeypatch.setattr(diagnostics, "FULL_BODY_MAX", 10)
    fake_http.route("https://site.test/b", 200, b"0123456789abcdef")
    with HttpRecorder(keep_bodies=True) as outer:
        with HttpRecorder("child") as child:
            get("https://site.test/b")
    with HttpRecorder() as plain:
        get("https://site.test/b")
    assert child.keep_bodies is True
    assert child.bodies == [b"0123456789"] and outer.bodies == [b"0123456789"]
    assert plain.bodies == [None] and plain.events[0]["bytes"] == 16


def test_a_response_that_cannot_be_sampled_is_still_returned(fake_http, monkeypatch):
    fake_http.route("https://site.test/a", 200, b"x")
    monkeypatch.setattr(diagnostics, "_sample", lambda *a: 1 / 0)
    with HttpRecorder() as rec:
        assert get("https://site.test/a").content == b"x"
    assert rec.events[0]["status"] == 200 and rec.events[0]["sample"] is None


# ---------------------------------------------------------------- scrubbing


def test_scrub_removes_controls_secrets_userinfo_and_secret_params(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-a-real-key")
    monkeypatch.setenv("SOME_VENDOR_API_KEY", "vendor-key-12345")  # by name pattern
    monkeypatch.setenv("ADMIN_EMAIL", "ops@example.test")
    monkeypatch.setenv("PLAIN_SETTING", "not-a-secret-at-all")
    text = ("a\x00b‮c\nd\te key sk-ant-not-a-real-key vendor-key-12345 mail ops@example.test "
            "url https://u:pw@h.test/x?token=abc&b=1 not-a-secret-at-all")
    assert scrub(text) == (
        "abc\nd\te key [REDACTED:ANTHROPIC_API_KEY] [REDACTED:SOME_VENDOR_API_KEY] mail [REDACTED:ADMIN_EMAIL] "
        "url https://h.test/x?token=REDACTED&b=1 not-a-secret-at-all")
    assert scrub(None) is None
    assert scrub("x" * 10, 5) == "xxxx…" and scrub("abcdefghij", 5, tail=True) == "…ghij"


def test_scrub_covers_the_service_account_json_parts(monkeypatch):
    key = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----\n"
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", json.dumps(
        {"type": "service_account", "private_key": key, "client_email": "reader@proj.iam.gserviceaccount.com"}))
    out = scrub(f"boom: {key.strip()} for reader@proj.iam.gserviceaccount.com")
    assert "MIIEvQIBADAN" not in out and "reader@proj" not in out
    assert out.count("[REDACTED:FIREBASE_SERVICE_ACCOUNT]") == 2


@pytest.mark.parametrize("name", ["token", "access_token", "X-Amz-Signature", "apiKey", "sig", "password",
                                  "client_secret", "auth", "AUTH_TOKEN", "api-key", "Key"])
def test_secret_param_names(name):
    assert is_secret_name(name)


@pytest.mark.parametrize("name", ["author", "keyword", "id", "page", "channel_id", "sort", "q", "signup"])
def test_ordinary_param_names(name):
    assert not is_secret_name(name)


def test_redact_url():
    assert redact_url("https://user:pass@h.test:8443/p/a?x=1&token=t#frag") == "https://h.test:8443/p/a?x=1&token=REDACTED#frag"
    assert redact_url("https://h.test/plain") == "https://h.test/plain"
    assert redact_url("https://h.test/?flag&key=") == "https://h.test/?flag&key=REDACTED"


def test_scrub_bytes_only_replaces_secret_values(monkeypatch):
    monkeypatch.setenv("EMAIL_PASSWORD", "p4ssw0rd-long")
    assert diagnostics.scrub_bytes(b"\x00bin p4ssw0rd-long \xff") == b"\x00bin [REDACTED:EMAIL_PASSWORD] \xff"


# ---------------------------------------------------------------- attempts (run_fetcher)


@pytest.fixture
def http_fetchers(fake_http):
    """Fake fetchers that make real requests (answered by fake_http); behaviour set per test."""
    fake_http.route("https://primary.test/missing", 404, b"<html>404 page</html>")
    fake_http.route("https://fallback.test/page", 200, b"<html>not a feed</html>")
    fake_http.route("https://ok.test/feed", 200, b"<rss>items</rss>", "application/rss+xml")
    saved = dict(FETCHERS)

    class Primary:
        type = "test-diag-primary"
        mode = "raise"

        def fetch(self, source, since):
            resp = get("https://primary.test/missing")
            if self.mode == "raise":
                resp.raise_for_status()
            return FetchResult(source.id, [], ok=False, error="primary said no")

    class Fallback:
        type = "test-diag-fallback"
        mode = "raise"

        def fetch(self, source, since):
            if self.mode == "raise":
                get("https://fallback.test/page")
                raise ValueError("not a feed: https://fallback.test/page")
            get("https://ok.test/feed")
            return FetchResult(source.id, [RawItem("https://ok.test/1", "One", source.id, NOW)], ok=True,
                               warnings=["1 of 2 pages failed"])

    FETCHERS[Primary.type] = Primary()
    FETCHERS[Fallback.type] = Fallback()
    yield FETCHERS[Primary.type], FETCHERS[Fallback.type]
    FETCHERS.clear()
    FETCHERS.update(saved)


def _src(**kw):
    kw.setdefault("type", "test-diag-primary")
    kw.setdefault("fallback", {"type": "test-diag-fallback", "scraper": "page"})
    return SourceConfig(id="s1", name="Source One", **kw)


def test_failing_primary_and_fallback_keep_both_attempts_with_tracebacks(http_fetchers):
    res = run_fetcher(_src(), NOW)
    assert not res.ok
    assert res.error == ("primary (test-diag-primary) failed: HTTPError: 404 Client Error: Not Found for url: "
                         "https://primary.test/missing; fallback (test-diag-fallback/page) failed: "
                         "ValueError: not a feed: https://fallback.test/page")
    prim, fb = res.attempts
    assert set(prim) == ATTEMPT_KEYS and set(fb) == ATTEMPT_KEYS
    assert (prim["fetcher"], prim["ok"], prim["http_total"]) == ("test-diag-primary", False, 1)
    assert prim["error"] == "HTTPError: 404 Client Error: Not Found for url: https://primary.test/missing"
    assert prim["traceback"].startswith("Traceback (most recent call last):")
    assert "raise_for_status" in prim["traceback"]
    assert prim["traceback"].rstrip().endswith("404 Client Error: Not Found for url: https://primary.test/missing")
    assert [(e["url"], e["status"], e["sample"]) for e in prim["http"]] == [
        ("https://primary.test/missing", 404, "<html>404 page</html>")]
    assert (fb["fetcher"], fb["ok"], fb["error"]) == ("test-diag-fallback/page", False,
                                                      "ValueError: not a feed: https://fallback.test/page")
    assert "ValueError: not a feed" in fb["traceback"]
    assert [(e["status"], e["sample"]) for e in fb["http"]] == [(200, "<html>not a feed</html>")]


def test_a_working_fallback_carries_both_attempts(http_fetchers):
    _, fallback = http_fetchers
    fallback.mode = "ok"
    res = run_fetcher(_src(), NOW)
    assert res.ok and res.fallback_used and res.warnings == ["1 of 2 pages failed"]
    prim, fb = res.attempts
    assert prim["ok"] is False and prim["traceback"]
    assert (fb["ok"], fb["error"], fb["traceback"], fb["warnings"]) == (True, None, None, ["1 of 2 pages failed"])
    assert [e["url"] for e in fb["http"]] == ["https://ok.test/feed"]


def test_ok_with_warnings_is_one_attempt(http_fetchers):
    _, fallback = http_fetchers
    fallback.mode = "ok"
    res = run_fetcher(_src(type="test-diag-fallback", fallback=None), NOW)
    (only,) = res.attempts
    assert res.ok and res.primary_ok is True and res.warnings == ["1 of 2 pages failed"]
    assert only["ok"] is True and only["warnings"] == ["1 of 2 pages failed"] and only["http_total"] == 1
    assert (only["fetcher"], only["error"], only["traceback"]) == ("test-diag-fallback", None, None)


def test_a_not_ok_result_has_no_traceback(http_fetchers):
    primary, _ = http_fetchers
    primary.mode = "notok"
    res = run_fetcher(_src(fallback=None), NOW)
    (only,) = res.attempts
    assert (only["ok"], only["error"], only["traceback"]) == (False, "primary said no", None)
    assert only["http"][0]["status"] == 404


def test_unknown_type_and_invalid_fallback_config_still_give_attempts(http_fetchers):
    res = run_fetcher(SourceConfig(id="s1", name="S", type="nope"), NOW)
    (only,) = res.attempts
    assert only["fetcher"] == "nope" and only["error"].startswith("UnknownSourceType") and only["http"] == []
    # "id" in the fallback clashes with the source's own: an invalid fallback config
    res = run_fetcher(_src(fallback={"type": "test-diag-fallback", "id": "x"}), NOW)
    prim, fb = res.attempts
    assert prim["fetcher"] == "test-diag-primary" and fb["fetcher"] == "test-diag-fallback"
    assert fb["error"].startswith("invalid fallback config:") and "TypeError" in fb["traceback"]
    assert "invalid fallback config" in res.error


def test_traceback_is_capped_keeping_the_tail(http_fetchers, monkeypatch):
    class Huge:
        type = "test-diag-huge"

        def fetch(self, source, since):
            raise RuntimeError("start " + "x" * 10_000 + " THE END")

    FETCHERS[Huge.type] = Huge()
    res = run_fetcher(SourceConfig(id="s1", name="S", type=Huge.type), NOW)
    (only,) = res.attempts
    assert len(only["traceback"]) == diagnostics.TEXT_MAX
    assert only["traceback"].startswith("…") and only["traceback"].rstrip().endswith("THE END")
    assert res.error.startswith("RuntimeError: start xxx")  # the result's own error is untouched


def test_cap_events_keeps_the_first_failures_and_the_last_requests():
    events = [{"status": 500 if i < 30 else 200, "error": None, "i": i} for i in range(50)]
    events[45]["status"], events[45]["error"] = None, "Timeout: slow"
    kept = cap_events(events)
    assert [e["i"] for e in kept] == list(range(20)) + list(range(40, 50))
    assert cap_events(events[:5]) == events[:5]
    many = [{"status": 404, "error": None, "i": i} for i in range(100)]
    assert [e["i"] for e in cap_events(many)] == list(range(20)) + list(range(90, 100))


def test_attempt_events_are_capped_but_counted(fake_http):
    fake_http.default = (200, b"ok", "text/plain", {})

    class Many:
        type = "test-diag-many"

        def fetch(self, source, since):
            for n in range(40):
                get(f"https://site.test/{n}")
            return FetchResult(source.id, [], ok=True)

    FETCHERS[Many.type] = Many()
    try:
        res = run_fetcher(SourceConfig(id="s1", name="S", type=Many.type), NOW)
    finally:
        FETCHERS.pop(Many.type)
    (only,) = res.attempts
    assert only["http_total"] == 40
    assert [e["url"] for e in only["http"]] == [f"https://site.test/{n}" for n in range(30, 40)]


# ---------------------------------------------------------------- error records


def ev(url, status=200, error=None, sample="body", content_type="text/html"):
    return {"method": "GET", "url": url, "status": status, "content_type": content_type, "elapsed_s": 0.1,
            "bytes": 4, "sample": sample, "error": error}


def attempt(fetcher, ok, http, error=None, traceback=None, warnings=()):
    return diagnostics.attempt_record(fetcher, ok=ok, error=error, traceback=traceback, events=http,
                                      duration_s=1.0, warnings=warnings)


def result(attempts, ok=False, error="boom", **kw):
    return FetchResult("s1", [], ok=ok, error=error, attempts=attempts, **kw)


SRC = SourceConfig(id="s1", name="Source One", type="scraper", scraper="youtube_page")


def record(attempts, kind="failed", **kw):
    return build_error_record(SRC, result(attempts, **kw), kind=kind, alert="the alert", at=NOW)


def test_record_fields_and_the_last_failed_request_of_the_first_failed_attempt():
    rec = record([
        attempt("scraper/youtube_page", False, [ev("https://a/1"), ev("https://a/2", 404, sample="nf"),
                                                ev("https://a/3", 500, sample="ise"), ev("https://a/4")],
                error="RuntimeError: page", traceback="TB primary"),
        attempt("rss", False, [ev("https://b/1", 404)], error="HTTPError: 404", traceback="TB fallback"),
    ], error="primary (scraper/youtube_page) failed: ...; fallback (rss) failed: ...")
    assert isinstance(rec, ErrorRecord)
    d = rec.as_dict()
    assert set(d) == {f.name for f in ErrorRecord.__dataclass_fields__.values()}
    assert (d["source_id"], d["source_name"], d["kind"], d["fetcher"]) == ("s1", "Source One", "failed",
                                                                           "scraper/youtube_page")
    assert (d["endpoint"], d["status_code"], d["response_sample"]) == ("GET https://a/3", 500, "ise")
    assert d["response_content_type"] == "text/html"
    assert d["error"] == "primary (scraper/youtube_page) failed: ...; fallback (rss) failed: ..."
    assert d["traceback"] == "TB primary" and d["alert"] == "the alert"
    assert d["timestamp"] == "2026-10-25T04:10:00Z"
    assert [a["fetcher"] for a in d["attempts"]] == ["scraper/youtube_page", "rss"]
    json.dumps(d)  # serializable as is


def test_record_a_200_that_was_not_a_feed_is_the_endpoint():
    rec = record([attempt("rss", False, [ev("https://blogs.test/", 200, sample="<html>")],
                          error="ValueError: not a feed")])
    assert (rec.endpoint, rec.status_code, rec.response_sample, rec.fetcher) == (
        "GET https://blogs.test/", 200, "<html>", "rss")


def test_record_an_exception_counts_as_a_failed_request():
    rec = record([attempt("rss", False, [ev("https://a/1"), ev("https://a/2", None, error="ConnectionError: x",
                                                                    sample=None, content_type=None)])])
    assert (rec.endpoint, rec.status_code, rec.response_sample) == ("GET https://a/2", None, None)


def test_record_falls_through_to_the_first_failed_attempt_with_requests():
    rec = record([attempt("scraper/youtube_page", False, [], error="no requests", traceback="TB1"),
                  attempt("rss", False, [ev("https://feed/", 404)], error="HTTPError", traceback="TB2")])
    assert (rec.fetcher, rec.endpoint, rec.status_code, rec.traceback) == ("rss", "GET https://feed/", 404, "TB2")


def test_record_without_failed_requests_uses_the_last_request():
    rec = record([attempt("scraper/youtube_page", True, [ev("https://a/1", 200), ev("https://a/2", 200, sample="last")],
                          warnings=["1 of 2 pages failed"])],
                 kind="degraded", ok=True, error=None, warnings=["1 of 2 pages failed"])
    assert (rec.kind, rec.fetcher, rec.endpoint, rec.response_sample) == (
        "degraded", "scraper/youtube_page", "GET https://a/2", "last")
    assert rec.error == "1 of 2 pages failed" and rec.traceback is None


def test_record_without_any_request():
    rec = record([attempt("scraper/youtube_page", False, [], error="E1", traceback="TB1"),
                  attempt("scraper/sas_communities", False, [], error="E2", traceback="TB2")])
    assert (rec.fetcher, rec.endpoint, rec.status_code, rec.response_sample, rec.traceback) == (
        "scraper/youtube_page", None, None, None, "TB1")
    rec = build_error_record(SRC, FetchResult("s1", [], ok=False, error="x"), kind="failed", alert="a", at=NOW)
    assert (rec.fetcher, rec.endpoint, rec.attempts, rec.traceback) == ("scraper/youtube_page", None, [], None)


def test_record_degraded_default_error_names_the_failed_primary():
    rec = record([attempt("scraper/youtube_page", False, [], error="RuntimeError: 404"),
                  attempt("rss", True, [], warnings=["w1"])],
                 kind="degraded", ok=True, error=None, fallback_used=True, primary_error="RuntimeError: 404",
                 warnings=["w1"])
    assert rec.error == "primary (scraper/youtube_page) failed: RuntimeError: 404; w1"


def test_record_overrides_scrubbing_and_caps(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secretsecretsecret")
    rec = build_error_record(
        SRC, result([attempt("x", False, [], error="has ghp_secretsecretsecret", traceback="tb ghp_secretsecretsecret")]),
        kind="failed", alert="alert ghp_secretsecretsecret\x00", at=datetime(2026, 10, 25, 7, 10, tzinfo=timezone(timedelta(hours=3))),
        error="E " + "y" * 9000 + " ghp_secretsecretsecret", traceback="T" * 9000 + " end")
    assert len(rec.error) == diagnostics.TEXT_MAX and rec.error.endswith("…")
    assert len(rec.traceback) == diagnostics.TEXT_MAX and rec.traceback.endswith(" end")
    assert rec.alert == "alert [REDACTED:GITHUB_TOKEN]" and rec.timestamp == "2026-10-25T04:10:00Z"
    assert "ghp_secret" not in json.dumps(rec.as_dict())
    with pytest.raises(ValueError, match="kind"):
        build_error_record(SRC, result([]), kind="silent", alert="a", at=NOW)


def test_utc_iso_takes_naive_as_utc():
    assert diagnostics.utc_iso(datetime(2026, 1, 2, 3, 4, 5, 999)) == "2026-01-02T03:04:05Z"


# ---------------------------------------------------------------- errors.json


def test_write_errors_json_shape_and_atomicity(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_SHA", "abc123")
    rec = record([attempt("rss", False, [ev("https://a/1", 404)])])
    path = write_errors_json(tmp_path / "deep" / "dir" / "errors.json", run_id=7, mode="send", errors=[rec],
                             now=NOW)
    doc = json.loads(path.read_text())
    assert doc == {"schema_version": 1, "run_id": 7, "mode": "send", "git_sha": "abc123",
                   "generated_at": "2026-10-25T04:10:00Z", "errors": [rec.as_dict()]}
    assert read_errors_json(path) == doc
    assert sorted(p.name for p in path.parent.iterdir()) == ["errors.json"]  # no temporary file left
    assert path.stat().st_mode & 0o777 == 0o644

    monkeypatch.delenv("GITHUB_SHA")
    write_errors_json(path, run_id=None, mode="send", errors=[])
    doc = json.loads(path.read_text())
    assert doc["git_sha"] is None and doc["run_id"] is None and doc["errors"] == []

    def broken(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(json, "dump", broken)
    with pytest.raises(RuntimeError):
        write_errors_json(path, run_id=8, mode="send", errors=[rec])
    assert json.loads(path.read_text())["errors"] == []  # the old file is intact
    assert sorted(p.name for p in path.parent.iterdir()) == ["errors.json"]


@pytest.mark.parametrize("content, message", [
    (None, "cannot read"),
    ("{not json", "not valid JSON"),
    ('{"schema_version": 2, "errors": []}', "schema_version 1"),
    ('[1, 2]', "schema_version 1"),
    ('{"schema_version": 1, "errors": {}}', "'errors' must be a list"),
    ('{"schema_version": 1, "errors": [{"kind": "failed"}]}', "'errors' must be a list"),
])
def test_read_errors_json_rejects_what_is_not_an_errors_file(tmp_path, content, message):
    path = tmp_path / "errors.json"
    if content is not None:
        path.write_text(content)
    with pytest.raises(ValueError, match=message):
        read_errors_json(path)
