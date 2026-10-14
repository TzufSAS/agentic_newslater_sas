"""Canonical URLs: the dedupe key for every item."""

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_PREFIXES = ("utm_",)
_TRACKING_KEYS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "ref_src", "feature", "si"}
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}


def canonicalize_url(url: str) -> str:
    """Normalize a URL so the same page always maps to the same string.

    https scheme, lowercase host without default port, no fragment, no tracking
    params, sorted query, no trailing slash (except the root). YouTube video links
    collapse to https://www.youtube.com/watch?v=<id>.
    """
    url = url.strip()
    if not url:
        raise ValueError("empty URL")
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
        elif parts.path.startswith("/shorts/"):
            video_id = parts.path.split("/")[2] or None
        if video_id:
            return f"https://www.youtube.com/watch?v={video_id}"
        host = "www.youtube.com"

    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    return urlunsplit(("https", host, path, urlencode(sorted(query)), ""))
