"""Thin HTTP client for Google OAuth 2.0, the Google Calendar API and the Gmail API."""

import base64
import binascii
import logging
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from email.utils import getaddresses
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from app.core.config import get_settings
from app.integrations import http
from app.integrations.http import TokenResponse

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
MESSAGES_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"

CALENDAR_READONLY_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
CALENDAR_EVENTS_SCOPE = "https://www.googleapis.com/auth/calendar.events"
GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
SCOPES = [
    "openid",
    "email",
    CALENDAR_READONLY_SCOPE,
    CALENDAR_EVENTS_SCOPE,
    GMAIL_READONLY_SCOPE,
    GMAIL_SEND_SCOPE,
]

_TIMEOUT_SECONDS = 10
_MAX_EVENT_PAGES = 5
_MAX_BODY_CHARS = 15_000
# Gmail lists only ids; the summary of each message is a request of its own.
_MESSAGE_WORKERS = 8
_SUMMARY_HEADERS = ["From", "To", "Subject"]

# Google also reports quota limits as a 403 with one of these reasons.
_RATE_LIMIT_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})

logger = logging.getLogger(__name__)

# Replaced in tests to avoid real network calls.
_transport: httpx.BaseTransport | None = None


class GoogleError(http.ProviderAPIError):
    """Google could not be reached or returned an unexpected response."""


class GoogleAuthError(GoogleError, http.ProviderAuthError):
    """Google rejected the credentials; the user has to authorize again."""


class GoogleNotFoundError(GoogleError, http.ProviderNotFoundError):
    """The requested resource does not exist in the account."""


def _client() -> httpx.Client:
    return httpx.Client(transport=_transport, timeout=_TIMEOUT_SECONDS)


def _is_rate_limited(response: httpx.Response) -> bool:
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    try:
        errors = response.json().get("error", {}).get("errors", [])
    except (ValueError, AttributeError):
        return False
    return any(isinstance(e, dict) and e.get("reason") in _RATE_LIMIT_REASONS for e in errors)


def _send(client: httpx.Client, method: str, url: str, **kwargs: Any) -> httpx.Response:
    return http.send(
        client, method, url, error=GoogleError, is_rate_limited=_is_rate_limited, **kwargs
    )


def _request(method: str, url: str, **kwargs: Any) -> httpx.Response:
    with _client() as client:
        return _send(client, method, url, **kwargs)


def build_authorization_url(state: str) -> str:
    settings = get_settings()
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(params)}"


def _token_request(data: dict[str, str]) -> TokenResponse:
    settings = get_settings()
    response = _request(
        "POST",
        TOKEN_URL,
        data={
            **data,
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
        },
    )
    if response.status_code in (400, 401):
        raise GoogleAuthError("Google rejected the authorization grant")
    if response.status_code != 200:
        raise GoogleError(f"Google token endpoint returned {response.status_code}")

    body = response.json()
    return TokenResponse(
        access_token=body["access_token"],
        expires_in=int(body.get("expires_in", 3600)),
        scope=body.get("scope", ""),
        refresh_token=body.get("refresh_token"),
    )


def exchange_code(code: str) -> TokenResponse:
    return _token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": get_settings().google_redirect_uri,
        }
    )


def refresh_access_token(refresh_token: str) -> TokenResponse:
    return _token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})


def revoke_token(token: str) -> bool:
    """Revoke a token at Google. Returns False if Google did not confirm the revocation."""
    try:
        return _request("POST", REVOKE_URL, data={"token": token}).status_code == 200
    except GoogleError:
        return False


def _call(
    client: httpx.Client,
    method: str,
    url: str,
    access_token: str,
    *,
    params: dict[str, Any] | None = None,
    json: dict[str, Any] | None = None,
) -> Any:
    response = _send(
        client,
        method,
        url,
        params=params,
        json=json,
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if response.status_code == 401:
        raise GoogleAuthError("Google rejected the access token")
    if response.status_code == 404:
        raise GoogleNotFoundError("Google did not find the resource")
    if response.status_code != 200:
        # Typically a 403: the API is not enabled in the Google Cloud project, or a quota.
        logger.warning("Google API returned %s for %s", response.status_code, url)
        raise GoogleError(f"Google API returned {response.status_code}")
    return response.json()


def _get(
    client: httpx.Client, url: str, access_token: str, params: dict[str, Any] | None = None
) -> Any:
    return _call(client, "GET", url, access_token, params=params)


def _authorized_get(url: str, access_token: str, params: dict[str, Any] | None = None) -> Any:
    with _client() as client:
        return _get(client, url, access_token, params)


def get_account_email(access_token: str) -> str:
    email = _authorized_get(USERINFO_URL, access_token).get("email")
    if not email:
        raise GoogleError("Google did not return the account email")
    return email.lower()


def list_events(access_token: str, *, time_min: datetime, time_max: datetime) -> list[dict]:
    """Return the raw events of the primary calendar between the two instants."""
    params: dict[str, Any] = {
        "timeMin": time_min.isoformat(),
        "timeMax": time_max.isoformat(),
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": 250,
    }
    events: list[dict] = []
    for _ in range(_MAX_EVENT_PAGES):
        body = _authorized_get(EVENTS_URL, access_token, params)
        events.extend(body.get("items", []))
        page_token = body.get("nextPageToken")
        if not page_token:
            break
        params["pageToken"] = page_token
    return events


def create_event(access_token: str, event: dict[str, Any]) -> dict:
    """Create an event in the primary calendar and return it as Google stored it."""
    with _client() as client:
        return _call(client, "POST", EVENTS_URL, access_token, json=event)


def _event_url(event_id: str) -> str:
    return f"{EVENTS_URL}/{quote(event_id, safe='')}"


def get_event(access_token: str, event_id: str) -> dict:
    """Return one event of the primary calendar. Raises `GoogleNotFoundError` if it is gone."""
    return _authorized_get(_event_url(event_id), access_token)


def patch_event(
    access_token: str, event_id: str, changes: dict[str, Any], *, notify: bool = False
) -> dict:
    """Change the given fields of an event and return it as Google stored it.

    With `notify`, Google emails the change to the guests (or the answer to the organizer);
    otherwise nobody is told.
    """
    with _client() as client:
        return _call(
            client,
            "PATCH",
            _event_url(event_id),
            access_token,
            params={"sendUpdates": "all" if notify else "none"},
            json=changes,
        )


# --- Gmail -----------------------------------------------------------------------


@dataclass(frozen=True)
class GmailMessage:
    id: str
    thread_id: str
    sender: str
    recipients: str
    subject: str
    snippet: str
    received_at_ms: int
    unread: bool
    # Plain text of the message; only filled when the full message is requested.
    body: str | None = None
    body_truncated: bool = False
    # Headers needed to answer; only filled when the full message is requested.
    to_addresses: tuple[str, ...] = ()
    cc_addresses: tuple[str, ...] = ()
    reply_to: str = ""
    rfc_message_id: str = ""
    references: str = ""


def _addresses(value: str) -> tuple[str, ...]:
    return tuple(address for _, address in getaddresses([value]) if address)


class _TextExtractor(HTMLParser):
    """Keeps the visible text of an HTML message."""

    _SKIPPED = {"script", "style", "head", "title"}
    _BREAKS = {"br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4", "blockquote"}

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIPPED:
            self._skipping += 1
        elif tag in self._BREAKS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIPPED and self._skipping:
            self._skipping -= 1

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self._parts.append(data)

    def text(self) -> str:
        lines = (" ".join(line.split()) for line in "".join(self._parts).splitlines())
        return "\n".join(line for line in lines if line)


def _decode_part(part: dict) -> str:
    data = part.get("body", {}).get("data")
    if not data:
        return ""
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return ""


def _find_part(payload: dict, mime_type: str) -> dict | None:
    """First part of the given type, leaving attachments out."""
    if payload.get("mimeType") == mime_type and not payload.get("filename"):
        return payload
    for part in payload.get("parts", []):
        found = _find_part(part, mime_type)
        if found is not None:
            return found
    return None


def _body_text(payload: dict) -> str:
    plain = _find_part(payload, "text/plain")
    if plain is not None and (text := _decode_part(plain).strip()):
        return text
    html = _find_part(payload, "text/html")
    if html is None:
        return ""
    extractor = _TextExtractor()
    extractor.feed(_decode_part(html))
    return extractor.text()


def _to_message(raw: dict, *, with_body: bool) -> GmailMessage:
    payload = raw.get("payload", {})
    headers = {h.get("name", "").lower(): h.get("value", "") for h in payload.get("headers", [])}
    body: str | None = None
    truncated = False
    if with_body:
        full = _body_text(payload)
        truncated = len(full) > _MAX_BODY_CHARS
        body = full[:_MAX_BODY_CHARS]
    reply_to = _addresses(headers.get("reply-to", ""))
    return GmailMessage(
        id=raw["id"],
        thread_id=raw.get("threadId", raw["id"]),
        sender=headers.get("from", ""),
        recipients=headers.get("to", ""),
        subject=headers.get("subject", ""),
        snippet=raw.get("snippet", ""),
        received_at_ms=int(raw.get("internalDate", 0)),
        unread="UNREAD" in raw.get("labelIds", []),
        body=body,
        body_truncated=truncated,
        to_addresses=_addresses(headers.get("to", "")),
        cc_addresses=_addresses(headers.get("cc", "")),
        reply_to=reply_to[0] if reply_to else "",
        rfc_message_id=headers.get("message-id", ""),
        references=headers.get("references", ""),
    )


def _list_message_ids(client: httpx.Client, access_token: str, params: dict[str, Any]) -> list[str]:
    listing = _get(client, MESSAGES_URL, access_token, params)
    return [item["id"] for item in listing.get("messages", [])]


def _get_summary(client: httpx.Client, access_token: str, message_id: str) -> GmailMessage | None:
    try:
        raw = _get(
            client,
            f"{MESSAGES_URL}/{message_id}",
            access_token,
            {"format": "metadata", "metadataHeaders": _SUMMARY_HEADERS},
        )
    except GoogleNotFoundError:
        # Deleted between the listing and the read.
        return None
    return _to_message(raw, with_body=False)


def list_messages(
    access_token: str, *, max_results: int, unread_only: bool = False, query: str | None = None
) -> list[GmailMessage]:
    """Return the most recent messages of the inbox, newest first, without their bodies."""
    params: dict[str, Any] = {"labelIds": "INBOX", "maxResults": max_results}
    search = " ".join(part for part in ("is:unread" if unread_only else "", query or "") if part)
    if search:
        params["q"] = search
    with _client() as client:
        ids = _list_message_ids(client, access_token, params)
        if not ids:
            return []
        # One after another, these requests made the inbox take several seconds to load.
        with ThreadPoolExecutor(max_workers=min(_MESSAGE_WORKERS, len(ids))) as pool:
            found = list(pool.map(lambda i: _get_summary(client, access_token, i), ids))
    return [message for message in found if message is not None]


def count_unread(access_token: str, *, max_results: int) -> tuple[int, GmailMessage | None]:
    """Count the unread messages of the inbox, up to `max_results`, and read the newest one."""
    params = {"labelIds": "INBOX", "maxResults": max_results, "q": "is:unread"}
    with _client() as client:
        ids = _list_message_ids(client, access_token, params)
        latest = _get_summary(client, access_token, ids[0]) if ids else None
    return len(ids), latest


def get_message(access_token: str, message_id: str) -> GmailMessage:
    """Return one message with its text. Attachments are not downloaded."""
    raw = _authorized_get(f"{MESSAGES_URL}/{message_id}", access_token, {"format": "full"})
    return _to_message(raw, with_body=True)


def send_message(
    access_token: str,
    *,
    sender: str,
    to: Sequence[str],
    cc: Sequence[str],
    subject: str,
    body: str,
    thread_id: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> dict:
    """Send a plain-text message from the account; with `thread_id`, as an answer in that thread.

    Gmail keeps a copy in the sent folder. Returns the id and thread of the sent message.
    """
    message = EmailMessage()
    message["From"] = sender
    message["To"] = ", ".join(to)
    if cc:
        message["Cc"] = ", ".join(cc)
    message["Subject"] = subject
    if in_reply_to:
        # Mail clients group the answer with the original through these headers.
        message["In-Reply-To"] = in_reply_to
        message["References"] = f"{references} {in_reply_to}".strip()
    message.set_content(body)

    payload: dict[str, Any] = {
        "raw": base64.urlsafe_b64encode(message.as_bytes()).decode("ascii"),
    }
    if thread_id:
        payload["threadId"] = thread_id
    with _client() as client:
        return _call(client, "POST", f"{MESSAGES_URL}/send", access_token, json=payload)
