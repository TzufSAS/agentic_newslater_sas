"""Subscribers read from Firestore: the ``subscribers`` collection of the subscription page's project.

Read-only, over the Firestore REST API (no SDK): ``GET .../documents/subscribers`` page by page,
the typed JSON values decoded into plain Python, then the same ``parse_records`` pipeline the YAML
source uses, so a bad document is skipped with a problem line naming its uid and never aborts the
run. The document id is the Firebase Auth uid; the shape is documented in ``digest.subscribers``.

Credentials (``FirestoreSubscribers.from_env``)::

    FIREBASE_PROJECT_ID       default sas-digest-subscribe-699ec
    FIREBASE_SERVICE_ACCOUNT  a service account key as a JSON string; when unset, Application
                              Default Credentials (GOOGLE_APPLICATION_CREDENTIALS, Workload
                              Identity Federation, gcloud) are looked up when the load runs

The key, the access token, the response bodies and the subscribers' email addresses are never
logged, never put in an exception message and never part of ``LoadResult.error`` or a problem
line: an error names the HTTP status, Firestore's error ``status`` word (``PERMISSION_DENIED``)
or the exception type, nothing else.

google-auth is imported inside the functions that need it, so importing this module is cheap.
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from digest.subscribers import LoadResult, parse_records
from digest.topics import Taxonomy

logger = logging.getLogger(__name__)

DEFAULT_PROJECT_ID = "sas-digest-subscribe-699ec"
DATASTORE_SCOPE = "https://www.googleapis.com/auth/datastore"
API_ROOT = "https://firestore.googleapis.com/v1"
COLLECTION = "subscribers"
MAX_PAGE_SIZE = 300  # the most Firestore returns per page
MAX_PAGES = 200  # a loop guard (60,000 documents at the full page size), not a real limit
NO_CREDENTIALS = "no Google credentials (set FIREBASE_SERVICE_ACCOUNT or use Workload Identity)"

_PROJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{3,80}")
_STATUS_WORD = re.compile(r"[A-Z][A-Z_]{2,39}")  # Firestore's error "status", e.g. PERMISSION_DENIED
_TIMESTAMP = re.compile(
    r"(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?([Zz]|[+-]\d{2}:\d{2})"
)
_MAX_NAME_CHARS = 40
_MAX_DEPTH = 20  # nesting limit when decoding (Firestore allows 20)


class SubscriberSourceConfigError(ValueError):
    """The Firestore source is misconfigured (bad project id or service account key).

    The message never contains the offending value.
    """


# --- decoding Firestore's typed JSON values --------------------------------------------------


def _shown_name(name: str) -> str:
    """A field name for a problem line: short, and never anything that looks like an address."""
    if "@" in name:
        return "<name with @>"
    return name if len(name) <= _MAX_NAME_CHARS else name[:_MAX_NAME_CHARS] + "..."


def _parse_timestamp(text: str) -> datetime:
    """RFC 3339 -> tz-aware UTC datetime; nanosecond fractions are truncated to microseconds.

    Raises ValueError (without echoing the text) when it is not a valid timestamp.
    """
    m = _TIMESTAMP.fullmatch(text.strip())
    if m is None:
        raise ValueError("not an RFC 3339 timestamp")
    day, clock, fraction, zone = m.groups()
    micros = (fraction or "0")[:6].ljust(6, "0")
    if zone in ("Z", "z"):
        tz = UTC
    else:
        sign = -1 if zone[0] == "-" else 1
        offset = timedelta(hours=int(zone[1:3]), minutes=int(zone[4:6]))
        tz = timezone(sign * offset)  # ValueError when beyond +-24h
    value = datetime.fromisoformat(f"{day}T{clock}.{micros}").replace(tzinfo=tz)
    return value.astimezone(UTC)


_KINDS = ("stringValue", "booleanValue", "integerValue", "doubleValue", "timestampValue",
          "nullValue", "arrayValue", "mapValue")


def _decode_value(value: Any, path: str, problems: list[str], depth: int) -> Any:
    """One typed Firestore value -> plain Python. Anything unsupported or invalid is None plus a
    problem line naming the field (``path``) and the kind of value, never the value."""
    if not isinstance(value, Mapping):
        problems.append(f"field {path!r} has an unsupported value type (unknown)")
        return None
    kind = next((k for k in _KINDS if k in value), None)
    if kind is None:
        other = next(iter(value), None)
        other = other if isinstance(other, str) and re.fullmatch(r"[A-Za-z]{3,30}", other) else "unknown"
        problems.append(f"field {path!r} has an unsupported value type ({other})")
        return None
    if depth > _MAX_DEPTH:
        problems.append(f"field {path!r} is nested too deeply")
        return None
    raw = value[kind]
    try:
        if kind == "nullValue":
            return None
        if kind == "stringValue":
            if isinstance(raw, str):
                return raw
        elif kind == "booleanValue":
            if isinstance(raw, bool):
                return raw
        elif kind == "integerValue":
            if isinstance(raw, (str, int)) and not isinstance(raw, bool):
                return int(raw)  # the REST API sends 64-bit integers as strings
        elif kind == "doubleValue":
            if isinstance(raw, (str, int, float)) and not isinstance(raw, bool):
                return float(raw)  # a number, or "NaN" / "Infinity" / "-Infinity"
        elif kind == "timestampValue":
            if isinstance(raw, str):
                return _parse_timestamp(raw)
        elif kind == "arrayValue":
            if isinstance(raw, Mapping):
                items = raw.get("values", [])  # an empty array has no "values"
                if isinstance(items, list):
                    return [_decode_value(v, f"{path}[{i}]", problems, depth + 1) for i, v in enumerate(items)]
        elif kind == "mapValue":
            if isinstance(raw, Mapping):
                fields = raw.get("fields", {})  # an empty map has no "fields"
                if isinstance(fields, Mapping):
                    return {
                        str(k): _decode_value(v, f"{path}.{_shown_name(str(k))}", problems, depth + 1)
                        for k, v in fields.items()
                    }
    except (ValueError, OverflowError):
        pass
    problems.append(f"field {path!r} has an invalid value ({kind})")
    return None


def decode_fields(fields: Mapping[str, Any] | None, problems: list[str] | None = None) -> dict[str, Any]:
    """A document's ``fields`` (Firestore REST JSON) -> a plain dict.

    stringValue, booleanValue, integerValue (str -> int), doubleValue, timestampValue (tz-aware UTC
    datetime), nullValue, arrayValue and mapValue (both recursive) are decoded. Any other kind
    (reference, geo point, bytes, ...) becomes None and appends a line to ``problems`` naming the
    field and the kind, never the value.
    """
    sink = problems if problems is not None else []
    return {
        str(k): _decode_value(v, _shown_name(str(k)), sink, 0)
        for k, v in (fields or {}).items()
    }


# --- credentials -----------------------------------------------------------------------------


def _service_account_credentials(raw: str):
    try:
        info = json.loads(raw)
    except ValueError:
        raise SubscriberSourceConfigError("FIREBASE_SERVICE_ACCOUNT is not valid JSON") from None
    if not isinstance(info, dict):
        raise SubscriberSourceConfigError("FIREBASE_SERVICE_ACCOUNT must be a JSON object (a service account key)")
    from google.oauth2 import service_account

    try:
        return service_account.Credentials.from_service_account_info(info, scopes=[DATASTORE_SCOPE])
    except Exception:  # noqa: BLE001  (the message could quote key material)
        raise SubscriberSourceConfigError(
            "FIREBASE_SERVICE_ACCOUNT is not a valid service account key"
        ) from None


# --- the source ------------------------------------------------------------------------------


class FirestoreSubscribers:
    """``SubscriberSource`` over the Firestore REST API. ``load`` never raises."""

    def __init__(
        self,
        project_id: str,
        *,
        credentials=None,
        session=None,
        page_size: int = MAX_PAGE_SIZE,
        timeout: float = 30,
    ) -> None:
        """``credentials``: a google-auth credentials object, or None to look up Application Default
        Credentials when the load runs. ``session``: a ``requests.Session``-like object (``get``);
        created on first use when None. ``page_size`` is clamped to 1..300."""
        if not isinstance(project_id, str) or not _PROJECT_ID.fullmatch(project_id):
            raise SubscriberSourceConfigError("the Firebase project id is not a valid project id")
        self.project_id = project_id
        self.page_size = max(1, min(int(page_size), MAX_PAGE_SIZE))
        self.timeout = timeout
        self._credentials = credentials
        self._session = session

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> FirestoreSubscribers:
        """Build from FIREBASE_PROJECT_ID and FIREBASE_SERVICE_ACCOUNT (see the module docstring).

        Raises SubscriberSourceConfigError, never echoing the value, for an invalid project id or
        service account key. Without a key nothing is looked up here: Application Default
        Credentials are resolved when ``load`` runs.
        """
        env = os.environ if env is None else env
        project_id = (env.get("FIREBASE_PROJECT_ID") or "").strip() or DEFAULT_PROJECT_ID
        raw = env.get("FIREBASE_SERVICE_ACCOUNT") or ""
        credentials = _service_account_credentials(raw) if raw.strip() else None
        return cls(project_id, credentials=credentials)

    @property
    def url(self) -> str:
        return f"{API_ROOT}/projects/{self.project_id}/databases/(default)/documents/{COLLECTION}"

    def load(self, taxonomy: Taxonomy) -> LoadResult:
        """Read, decode and validate every subscriber document. Never raises: an unreadable
        collection is ``LoadResult((), (), error=...)`` and an unusable document a problem line."""
        try:
            result = self._load(taxonomy)
        except _ReadError as e:
            result = LoadResult((), (), error=str(e))
        except Exception as e:  # noqa: BLE001  (defensive: the text could carry document content)
            result = LoadResult((), (), error=f"reading the Firestore subscribers failed ({type(e).__name__})")
        if result.error:
            logger.warning("could not read the Firestore subscribers: %s", result.error)
        else:
            logger.info("read %d Firestore subscriber(s), %d problem(s)", len(result.subscribers), len(result.problems))
        return result

    # -- internals --

    def _load(self, taxonomy: Taxonomy) -> LoadResult:
        problems: list[str] = []
        pairs: list[tuple[str, dict[str, Any]]] = []
        for doc in self._fetch_documents():
            name = doc.get("name") if isinstance(doc, Mapping) else None
            uid = name.rsplit("/", 1)[-1] if isinstance(name, str) else ""
            if not uid:
                problems.append("a Firestore document without a usable name was skipped")
                continue
            field_problems: list[str] = []
            fields = doc.get("fields")
            data = decode_fields(fields if isinstance(fields, Mapping) else None, field_problems)
            problems.extend(f"subscriber {uid}: {p}" for p in field_problems)
            pairs.append((uid, data))
        parsed = parse_records(pairs, taxonomy)
        return replace(parsed, problems=(*problems, *parsed.problems))

    def _fetch_documents(self) -> list[Any]:
        """Every document of the collection; raises _ReadError (no secrets in it) when it cannot."""
        headers = {"Authorization": f"Bearer {self._access_token()}", "Accept": "application/json"}
        session = self._http()
        documents: list[Any] = []
        page_token: str | None = None
        for _ in range(MAX_PAGES):
            params: dict[str, Any] = {"pageSize": self.page_size}
            if page_token:
                params["pageToken"] = page_token
            try:
                resp = session.get(self.url, params=params, headers=headers, timeout=self.timeout)
            except Exception as e:  # noqa: BLE001  (requests errors can quote the URL; keep the type only)
                raise _ReadError(f"Firestore request failed ({type(e).__name__})") from None
            code = getattr(resp, "status_code", None)
            try:
                body = resp.json()
            except Exception:  # noqa: BLE001
                body = None
            if code != 200:
                raise _ReadError(_http_error(code, body))
            if not isinstance(body, Mapping):
                raise _ReadError("Firestore returned an invalid response (not a JSON object)")
            page = body.get("documents")  # absent when the collection is empty
            if page is not None:
                if not isinstance(page, list):
                    raise _ReadError("Firestore returned an invalid response (documents is not a list)")
                documents.extend(page)
            page_token = body.get("nextPageToken")
            if not page_token:
                return documents
            if not isinstance(page_token, str):
                raise _ReadError("Firestore returned an invalid response (bad nextPageToken)")
        raise _ReadError(f"Firestore returned more than {MAX_PAGES} pages; giving up")

    def _http(self):
        if self._session is None:
            import requests

            self._session = requests.Session()
        return self._session

    def _access_token(self) -> str:
        """A bearer token; raises _ReadError when there are no usable credentials."""
        credentials = self._credentials
        if credentials is None:
            import google.auth
            from google.auth.exceptions import DefaultCredentialsError

            try:
                credentials, _project = google.auth.default(scopes=[DATASTORE_SCOPE])
            except DefaultCredentialsError:
                raise _ReadError(NO_CREDENTIALS) from None
            except Exception as e:  # noqa: BLE001
                raise _ReadError(f"Google credentials could not be loaded ({type(e).__name__})") from None
            self._credentials = credentials
        try:
            if not credentials.valid:
                from google.auth.transport.requests import Request

                credentials.refresh(Request())
            token = credentials.token
        except Exception as e:  # noqa: BLE001  (a RefreshError can quote the server's reply)
            raise _ReadError(f"could not get a Google access token ({type(e).__name__})") from None
        if not isinstance(token, str) or not token:
            raise _ReadError("could not get a Google access token (empty token)")
        return token


class _ReadError(Exception):
    """The collection could not be read; the message is safe to show (no secrets, no addresses)."""


def _http_error(code: Any, body: Any) -> str:
    """``Firestore returned HTTP 403 (PERMISSION_DENIED)``: the code and Firestore's status word only."""
    status = None
    if isinstance(body, Mapping) and isinstance(body.get("error"), Mapping):
        word = body["error"].get("status")
        if isinstance(word, str) and _STATUS_WORD.fullmatch(word):
            status = word
    shown = code if isinstance(code, int) else "?"
    return f"Firestore returned HTTP {shown}" + (f" ({status})" if status else "")
