"""Thin HTTP client for Microsoft identity platform (OAuth 2.0) and Microsoft Graph (RF03).

Covers what SyncTask uses of Outlook: the calendar (read, create and edit events, answer
invitations) and the mail (read the inbox, send and reply). Personal and work or school
accounts are both accepted.
"""

import html
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from app.core.config import get_settings
from app.integrations import http
from app.integrations.http import TokenResponse

GRAPH_URL = "https://graph.microsoft.com/v1.0"
ME_URL = f"{GRAPH_URL}/me"
EVENTS_URL = f"{GRAPH_URL}/me/events"
CALENDAR_VIEW_URL = f"{GRAPH_URL}/me/calendarView"
INBOX_URL = f"{GRAPH_URL}/me/mailFolders/inbox"
INBOX_MESSAGES_URL = f"{INBOX_URL}/messages"
MESSAGES_URL = f"{GRAPH_URL}/me/messages"

CALENDAR_READ_SCOPE = "Calendars.Read"
CALENDAR_WRITE_SCOPE = "Calendars.ReadWrite"
MAIL_READ_SCOPE = "Mail.Read"
MAIL_SEND_SCOPE = "Mail.Send"
# Minimal permissions (RNF07): read the profile, read and write the calendar, read and send mail.
# offline_access returns a refresh token, so the user does not have to sign in again each hour.
SCOPES = [
    "openid",
    "email",
    "offline_access",
    "User.Read",
    CALENDAR_WRITE_SCOPE,
    MAIL_READ_SCOPE,
    MAIL_SEND_SCOPE,
]

_GRAPH_SCOPE_PREFIX = "https://graph.microsoft.com/"
_TIMEOUT_SECONDS = 10
_MAX_EVENT_PAGES = 5
_EVENT_PAGE_SIZE = 100
_MAX_BODY_CHARS = 15_000
_EVENT_FIELDS = (
    "id,subject,start,end,isAllDay,location,webLink,isCancelled,isOrganizer,attendees,"
    "organizer,responseStatus"
)
# What SyncTask calls each answer to an invitation, and the Graph action that gives it.
_RESPONSE_ACTIONS = {"accepted": "accept", "declined": "decline", "tentative": "tentativelyAccept"}
_MESSAGE_FIELDS = (
    "id,conversationId,subject,from,toRecipients,bodyPreview,receivedDateTime,isRead,webLink"
)
# Graph only accepts an ordered filter when the ordering property is filtered first.
_UNREAD_FILTER = "receivedDateTime ge 1900-01-01T00:00:00Z and isRead eq false"
# Times are requested in UTC, so they can be compared with Google's.
_UTC_PREFERENCE = 'outlook.timezone="UTC"'

logger = logging.getLogger(__name__)

# Replaced in tests to avoid real network calls.
_transport: httpx.BaseTransport | None = None


class MicrosoftError(http.ProviderAPIError):
    """Microsoft could not be reached or returned an unexpected response."""


class MicrosoftAuthError(MicrosoftError, http.ProviderAuthError):
    """Microsoft rejected the credentials; the user has to authorize again."""


class MicrosoftNotFoundError(MicrosoftError, http.ProviderNotFoundError):
    """The requested resource does not exist in the account."""


def _tenant_url(path: str) -> str:
    return f"https://login.microsoftonline.com/{get_settings().microsoft_tenant}/oauth2/v2.0/{path}"


def authorization_endpoint() -> str:
    return _tenant_url("authorize")


def token_endpoint() -> str:
    return _tenant_url("token")


def normalize_scopes(scope: str) -> str:
    """Microsoft may return Graph permissions as full URLs; keep only their names."""
    return " ".join(part.removeprefix(_GRAPH_SCOPE_PREFIX) for part in scope.split())


def _client() -> httpx.Client:
    return httpx.Client(transport=_transport, timeout=_TIMEOUT_SECONDS)


def _is_rate_limited(response: httpx.Response) -> bool:
    return response.status_code == 429


def _send(client: httpx.Client, method: str, url: str, **kwargs: Any) -> httpx.Response:
    return http.send(
        client, method, url, error=MicrosoftError, is_rate_limited=_is_rate_limited, **kwargs
    )


# --- OAuth -------------------------------------------------------------------------


def build_authorization_url(state: str) -> str:
    settings = get_settings()
    params = {
        "client_id": settings.microsoft_client_id,
        "redirect_uri": settings.microsoft_redirect_uri,
        "response_type": "code",
        "response_mode": "query",
        "scope": " ".join(SCOPES),
        # Lets the user pick the account, instead of silently reusing the signed-in one.
        "prompt": "select_account",
        "state": state,
    }
    return f"{authorization_endpoint()}?{urlencode(params)}"


def _token_request(data: dict[str, str]) -> TokenResponse:
    settings = get_settings()
    with _client() as client:
        response = _send(
            client,
            "POST",
            token_endpoint(),
            data={
                **data,
                "client_id": settings.microsoft_client_id,
                "client_secret": settings.microsoft_client_secret,
                "scope": " ".join(SCOPES),
            },
        )
    if response.status_code in (400, 401):
        raise MicrosoftAuthError("Microsoft rejected the authorization grant")
    if response.status_code != 200:
        raise MicrosoftError(f"Microsoft token endpoint returned {response.status_code}")

    body = response.json()
    return TokenResponse(
        access_token=body["access_token"],
        expires_in=int(body.get("expires_in", 3600)),
        scope=normalize_scopes(body.get("scope", "")),
        refresh_token=body.get("refresh_token"),
    )


def exchange_code(code: str) -> TokenResponse:
    return _token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": get_settings().microsoft_redirect_uri,
        }
    )


def refresh_access_token(refresh_token: str) -> TokenResponse:
    # Microsoft may rotate the refresh token; the new one comes in the response.
    return _token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})


# --- Graph -------------------------------------------------------------------------


def _call(
    method: str,
    url: str,
    access_token: str,
    *,
    params: dict[str, Any] | None = None,
    json: dict[str, Any] | None = None,
    prefer: str | None = None,
) -> Any:
    headers = {"Authorization": f"Bearer {access_token}"}
    if prefer:
        headers["Prefer"] = prefer
    with _client() as client:
        response = _send(client, method, url, params=params, json=json, headers=headers)
    if response.status_code == 401:
        raise MicrosoftAuthError("Microsoft rejected the access token")
    if response.status_code == 404:
        raise MicrosoftNotFoundError("Microsoft did not find the resource")
    if not 200 <= response.status_code < 300:
        logger.warning("Microsoft Graph returned %s for %s", response.status_code, url)
        raise MicrosoftError(f"Microsoft Graph returned {response.status_code}")
    if response.status_code in (202, 204) or not response.content:
        # Sending mail and answering invitations return no body.
        return {}
    return response.json()


def get_account_email(access_token: str) -> str:
    me = _call("GET", ME_URL, access_token, params={"$select": "mail,userPrincipalName"})
    # Personal accounts may have no "mail"; their sign-in name is the address.
    email = me.get("mail") or me.get("userPrincipalName")
    if not email:
        raise MicrosoftError("Microsoft did not return the account email")
    return email.lower()


def _event_url(event_id: str) -> str:
    return f"{EVENTS_URL}/{quote(event_id, safe='')}"


def list_events(access_token: str, *, time_min: datetime, time_max: datetime) -> list[dict]:
    """Return the raw events of the default calendar between the two instants, in UTC."""
    url: str | None = CALENDAR_VIEW_URL
    params: dict[str, Any] | None = {
        "startDateTime": time_min.astimezone(UTC).isoformat(),
        "endDateTime": time_max.astimezone(UTC).isoformat(),
        "$orderby": "start/dateTime",
        "$select": _EVENT_FIELDS,
        "$top": _EVENT_PAGE_SIZE,
    }
    events: list[dict] = []
    for _ in range(_MAX_EVENT_PAGES):
        if url is None:
            break
        body = _call("GET", url, access_token, params=params, prefer=_UTC_PREFERENCE)
        events.extend(body.get("value", []))
        # The next link already carries every parameter.
        url, params = body.get("@odata.nextLink"), None
    return events


def create_event(access_token: str, event: dict[str, Any]) -> dict:
    """Create an event in the default calendar and return it as Microsoft stored it."""
    return _call("POST", EVENTS_URL, access_token, json=event, prefer=_UTC_PREFERENCE)


def get_event(access_token: str, event_id: str) -> dict:
    """Return one event. Raises `MicrosoftNotFoundError` if it is gone."""
    return _call(
        "GET",
        _event_url(event_id),
        access_token,
        params={"$select": _EVENT_FIELDS},
        prefer=_UTC_PREFERENCE,
    )


def patch_event(access_token: str, event_id: str, changes: dict[str, Any]) -> dict:
    """Change the given fields of an event and return it as Microsoft stored it.

    When the event has guests, Outlook sends them the update.
    """
    return _call("PATCH", _event_url(event_id), access_token, json=changes, prefer=_UTC_PREFERENCE)


def respond_to_event(
    access_token: str, event_id: str, response: str, comment: str | None = None
) -> None:
    """Accept, decline or tentatively accept an invitation; the organizer receives the answer."""
    _call(
        "POST",
        f"{_event_url(event_id)}/{_RESPONSE_ACTIONS[response]}",
        access_token,
        json={"comment": comment or "", "sendResponse": True},
    )


# --- Mail --------------------------------------------------------------------------


@dataclass(frozen=True)
class OutlookMessage:
    id: str
    sender_name: str
    sender_email: str
    recipients: str
    subject: str
    snippet: str
    received_at: datetime
    unread: bool
    web_link: str
    # Plain text of the message; only filled when the full message is requested.
    body: str | None = None
    body_truncated: bool = False
    to_addresses: tuple[str, ...] = ()
    # Only filled when the full message is requested.
    cc_addresses: tuple[str, ...] = ()
    reply_to: str = ""


def _address(entry: dict | None) -> tuple[str, str]:
    email = (entry or {}).get("emailAddress", {})
    return email.get("name", ""), email.get("address", "")


def _to_message(raw: dict, *, with_body: bool) -> OutlookMessage:
    sender_name, sender_email = _address(raw.get("from"))
    recipients = ", ".join(
        f"{name} <{address}>" if name and name != address else address
        for name, address in (_address(entry) for entry in raw.get("toRecipients", []))
    )
    body: str | None = None
    truncated = False
    if with_body:
        full = (raw.get("body") or {}).get("content", "").strip()
        truncated = len(full) > _MAX_BODY_CHARS
        body = full[:_MAX_BODY_CHARS]
    received = raw.get("receivedDateTime") or "1970-01-01T00:00:00Z"
    reply_to = [address for _, address in map(_address, raw.get("replyTo") or []) if address]
    return OutlookMessage(
        id=raw["id"],
        sender_name=sender_name,
        sender_email=sender_email,
        recipients=recipients,
        subject=raw.get("subject") or "",
        snippet=raw.get("bodyPreview", ""),
        received_at=datetime.fromisoformat(received.replace("Z", "+00:00")),
        unread=not raw.get("isRead", True),
        web_link=raw.get("webLink", ""),
        body=body,
        body_truncated=truncated,
        to_addresses=_address_list(raw.get("toRecipients")),
        cc_addresses=_address_list(raw.get("ccRecipients")),
        reply_to=reply_to[0] if reply_to else "",
    )


def _address_list(entries: list[dict] | None) -> tuple[str, ...]:
    return tuple(address for _, address in map(_address, entries or []) if address)


def list_messages(
    access_token: str, *, max_results: int, unread_only: bool = False, query: str | None = None
) -> list[OutlookMessage]:
    """Return the most recent messages of the inbox, newest first, without their bodies."""
    params: dict[str, Any] = {"$top": max_results, "$select": _MESSAGE_FIELDS}
    if query:
        # Graph does not combine a search with a filter or an ordering: those are applied here.
        params["$search"] = '"' + query.replace('"', "") + '"'
    else:
        params["$orderby"] = "receivedDateTime desc"
        if unread_only:
            params["$filter"] = _UNREAD_FILTER
    body = _call("GET", INBOX_MESSAGES_URL, access_token, params=params)
    messages = [_to_message(raw, with_body=False) for raw in body.get("value", [])]
    if query:
        messages = [m for m in messages if m.unread or not unread_only]
        messages.sort(key=lambda m: m.received_at, reverse=True)
    return messages


def count_unread(access_token: str, *, max_results: int) -> tuple[int, OutlookMessage | None]:
    """Count the unread messages of the inbox, up to `max_results`, and read the newest one."""
    inbox = _call("GET", INBOX_URL, access_token, params={"$select": "unreadItemCount"})
    count = min(int(inbox.get("unreadItemCount", 0)), max_results)
    if count == 0:
        return 0, None
    latest = list_messages(access_token, max_results=1, unread_only=True)
    return count, latest[0] if latest else None


def get_message(access_token: str, message_id: str) -> OutlookMessage:
    """Return one message with its text. Attachments are not downloaded."""
    raw = _call(
        "GET",
        f"{MESSAGES_URL}/{quote(message_id, safe='')}",
        access_token,
        params={"$select": f"{_MESSAGE_FIELDS},body,ccRecipients,replyTo"},
        prefer='outlook.body-content-type="text"',
    )
    return _to_message(raw, with_body=True)


def _recipients(addresses: Sequence[str]) -> list[dict]:
    return [{"emailAddress": {"address": address}} for address in addresses]


def send_mail(
    access_token: str, *, to: Sequence[str], cc: Sequence[str], subject: str, body: str
) -> None:
    """Send a plain-text message from the account; Outlook keeps a copy in the sent folder."""
    _call(
        "POST",
        f"{ME_URL}/sendMail",
        access_token,
        json={
            "message": {
                "subject": subject,
                "body": {"contentType": "Text", "content": body},
                "toRecipients": _recipients(to),
                "ccRecipients": _recipients(cc),
            },
            "saveToSentItems": True,
        },
    )


def reply_to_message(access_token: str, message_id: str, *, body: str, reply_all: bool) -> None:
    """Answer a message in its conversation, to the sender or to everyone in it.

    Outlook adds the original message below the answer and keeps a copy in the sent folder.
    """
    # The comment is placed in the HTML body of the answer, so the text is escaped.
    comment = html.escape(body).replace("\n", "<br>")
    _call(
        "POST",
        f"{MESSAGES_URL}/{quote(message_id, safe='')}/{'replyAll' if reply_all else 'reply'}",
        access_token,
        json={"comment": comment},
    )
