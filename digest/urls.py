"""Canonical URLs: the dedupe key for every item."""

from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

# Version of the canonicalization rules below. The store records it in its meta table.
# Any change that maps an existing URL to a different string must bump this and re-key
# the stored items (items.url, deliveries.item_url), or old items will reappear as new.
CANON_VERSION = 1

_TRACKING_PREFIXES = ("utm_",)
_TRACKING_KEYS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "ref_src", "feature", "si"}
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
_PATH_SAFE = "/:@!$&'()*+,;=-._~"


def canonicalize_url(url: str) -> str:
    """Normalize a URL so the same page always maps to the same string.

    https scheme, lowercase host without default port, no fragment, no tracking
    params, sorted query, normalized percent-encoding in the path, no trailing slash
    (except the root). YouTube video links collapse to https://www.youtube.com/watch?v=<id>.
    A bare "host.tld/path" is accepted; a relative href ("/path", "?q=1") is rejected,
    since the host it belongs to is unknown here.
    """
    url = url.strip()
    if not url:
        raise ValueError("empty URL")
    if url.startswith("?") or (url.startswith("/") and not url.startswith("//")):
        raise ValueError(f"relative URL has no host: {url!r}")
    if "://" not in url:
        url = "https://" + url.lstrip("/")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError(f"URL has no host: {url!r}")
    if parts.port and parts.port not in (80, 443):
        host = f"{host}:{parts.port}"

    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith(_TRACKING_PREFIXES) and k.lower() not in _TRACKING_KEYS
    ]

    if host in _YOUTUBE_HOSTS:
        video_id = None
        if host == "youtu.be":
            video_id = parts.path.strip("/").split("/")[0] or None
        elif parts.path == "/watch":
            video_id = dict(query).get("v")
        elif parts.path.startswith(("/shorts/", "/live/")):
            video_id = parts.path.split("/")[2] or None
        if video_id:
            return f"https://www.youtube.com/watch?v={video_id}"
        host = "www.youtube.com"

    # "/café/" and "/caf%C3%A9/" must give the same key.
    path = quote(unquote(parts.path or "/"), safe=_PATH_SAFE)
    if len(path) > 1:
        path = path.rstrip("/")
    return urlunsplit(("https", host, path, urlencode(sorted(query)), ""))
