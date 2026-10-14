import pytest

from digest.urls import canonicalize_url


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("http://Blogs.SAS.com/content/sgf/2026/10/13/post/", "https://blogs.sas.com/content/sgf/2026/10/13/post"),
        ("https://blogs.sas.com/content/x/?utm_source=rss&utm_medium=rss", "https://blogs.sas.com/content/x"),
        ("https://blogs.sas.com/content/x#comments", "https://blogs.sas.com/content/x"),
        ("https://example.com/", "https://example.com/"),
        ("https://example.com:443/a", "https://example.com/a"),
        ("https://example.com/a?b=2&a=1", "https://example.com/a?a=1&b=2"),
        ("https://www.youtube.com/watch?v=abcDEF12345&feature=youtu.be&t=10", "https://www.youtube.com/watch?v=abcDEF12345"),
        ("https://youtu.be/abcDEF12345?si=xyz", "https://www.youtube.com/watch?v=abcDEF12345"),
        ("https://m.youtube.com/shorts/abcDEF12345", "https://www.youtube.com/watch?v=abcDEF12345"),
        ("communities.sas.com/t5/x/ta-p/123", "https://communities.sas.com/t5/x/ta-p/123"),
        ("https://www.youtube.com/live/abcDEF12345?si=xyz", "https://www.youtube.com/watch?v=abcDEF12345"),
        ("https://youtube.com/live/abcDEF12345/", "https://www.youtube.com/watch?v=abcDEF12345"),
        ("https://example.com/café/", "https://example.com/caf%C3%A9"),
        ("https://example.com/caf%C3%A9/", "https://example.com/caf%C3%A9"),
        ("https://example.com/caf%c3%a9", "https://example.com/caf%C3%A9"),
        ("https://example.com/a%2Db%7Ec", "https://example.com/a-b~c"),
        ("https://example.com/a b", "https://example.com/a%20b"),
        ("//example.com/a/", "https://example.com/a"),
    ],
)
def test_canonicalize(raw, expected):
    assert canonicalize_url(raw) == expected


@pytest.mark.parametrize(
    "raw", ["http://Example.com/a/?utm_x=1#f", "https://example.com/café/x", "https://example.com/100%zz"]
)
def test_idempotent(raw):
    u = canonicalize_url(raw)
    assert canonicalize_url(u) == u


def test_percent_encoding_variants_share_a_key():
    variants = ["https://example.com/café/", "https://example.com/caf%C3%A9", "https://example.com/caf%c3%a9/"]
    assert len({canonicalize_url(v) for v in variants}) == 1


@pytest.mark.parametrize("bad", ["", "   ", "https://", "/content/x/2026/post", "?p=123", " /x"])
def test_rejects_bad(bad):
    with pytest.raises(ValueError):
        canonicalize_url(bad)
