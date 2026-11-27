"""Calendars of the user's connected Google and Microsoft accounts (RF05 and RF11)."""

import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.integrations import http
from app.integrations.google import client as google
from app.integrations.microsoft import client as microsoft
from app.models.connected_account import ConnectedAccount, Provider
from app.services import connections

Period = tuple[datetime, datetime] | tuple[date, date]


class CalendarAccountNotFoundError(Exception):
    """The account does not exist or belongs to another user."""


class CalendarAccountRequiredError(Exception):
    """Several accounts can create events and none was chosen."""


class CalendarPermissionMissingError(Exception):
    """No account, or not the chosen one, has the permission to create events."""


class CalendarEventNotFoundError(Exception):
    """The event does not exist in the account, or was cancelled."""


class CalendarEventNotEditableError(Exception):
    """Another person organizes the event, so only they can change it."""


class CalendarNotInvitedError(Exception):
    """The user organizes the event, or is not among its guests, so there is nothing to answer."""


@dataclass
class CalendarEvent:
    id: str
    account_id: uuid.UUID
    account_email: str
    provider: str
    title: str
    start: str
    end: str
    all_day: bool
    location: str | None
    html_link: str | None
    # The user organizes it, so SyncTask may change it (and the guests are told).
    editable: bool = False
    is_organizer: bool = True
    organizer_email: str | None = None
    # Other people invited.
    guest_count: int = 0
    # The user's answer to the invitation: needs_action, accepted, declined or tentative.
    # None when the user organizes the event.
    my_response: str | None = None


@dataclass
class AccountResult:
    account_id: uuid.UUID
    account_email: str
    provider: str
    status: str
    write_enabled: bool = False
    error: str | None = None


@dataclass
class CalendarResult:
    events: list[CalendarEvent] = field(default_factory=list)
    accounts: list[AccountResult] = field(default_factory=list)


def _is_microsoft(account: ConnectedAccount) -> bool:
    return account.provider == Provider.MICROSOFT.value


# --- Google ------------------------------------------------------------------------


_GOOGLE_RESPONSES = {
    "needsAction": "needs_action",
    "accepted": "accepted",
    "declined": "declined",
    "tentative": "tentative",
}


def _google_is_organizer(raw: dict) -> bool:
    # Google only sends "self" when it is true; an event without organizer is the user's own.
    organizer = raw.get("organizer")
    return organizer is None or bool(organizer.get("self"))


def _google_own_attendee(raw: dict) -> dict | None:
    return next((a for a in raw.get("attendees", []) if a.get("self")), None)


def _from_google(raw: dict, account: ConnectedAccount) -> CalendarEvent | None:
    start, end = raw.get("start", {}), raw.get("end", {})
    all_day = "date" in start
    start_value = start.get("date") or start.get("dateTime")
    end_value = end.get("date") or end.get("dateTime")
    if raw.get("status") == "cancelled" or not start_value or not end_value:
        return None

    is_organizer = _google_is_organizer(raw)
    own = _google_own_attendee(raw)
    my_response = None
    if not is_organizer and own is not None:
        my_response = _GOOGLE_RESPONSES.get(own.get("responseStatus", ""), "needs_action")
    return CalendarEvent(
        id=raw["id"],
        account_id=account.id,
        account_email=account.account_email,
        provider=account.provider,
        title=raw.get("summary") or "(Sin título)",
        start=start_value,
        end=end_value,
        all_day=all_day,
        location=raw.get("location"),
        html_link=raw.get("htmlLink"),
        editable=is_organizer,
        is_organizer=is_organizer,
        organizer_email=(raw.get("organizer") or {}).get("email") or account.account_email,
        guest_count=sum(1 for a in raw.get("attendees", []) if not a.get("self")),
        my_response=my_response,
    )


def _google_period(start: datetime | date, end: datetime | date) -> dict:
    if isinstance(start, datetime) and isinstance(end, datetime):
        # The unused key is cleared, so a patch can turn an all-day event into a timed one.
        return {
            "start": {"dateTime": start.isoformat(), "date": None},
            "end": {"dateTime": end.isoformat(), "date": None},
        }
    # Google expects the day after the last one.
    return {
        "start": {"date": start.isoformat(), "dateTime": None},
        "end": {"date": (end + timedelta(days=1)).isoformat(), "dateTime": None},
    }


def _google_changes(
    title: str | None, description: str | None, location: str | None, period: Period | None
) -> dict:
    changes: dict[str, Any] = {}
    if title is not None:
        changes["summary"] = title
    if description is not None:
        changes["description"] = description
    if location is not None:
        changes["location"] = location
    if period is not None:
        changes.update(_google_period(*period))
    return changes


def _google_new_event(
    title: str, period: Period, description: str | None, location: str | None
) -> dict:
    body = _google_changes(title, description or None, location or None, None)
    for key, value in _google_period(*period).items():
        body[key] = {k: v for k, v in value.items() if v is not None}
    return body


# --- Microsoft ---------------------------------------------------------------------


def _graph_instant(value: str) -> str:
    """Graph returns "2026-10-20T18:00:00.0000000" in the requested zone, which is UTC."""
    return datetime.fromisoformat(value[:19]).replace(tzinfo=UTC).isoformat()


_MICROSOFT_RESPONSES = {
    "none": "needs_action",
    "notResponded": "needs_action",
    "accepted": "accepted",
    "declined": "declined",
    "tentativelyAccepted": "tentative",
}


def _from_microsoft(raw: dict, account: ConnectedAccount) -> CalendarEvent | None:
    start = (raw.get("start") or {}).get("dateTime")
    end = (raw.get("end") or {}).get("dateTime")
    if raw.get("isCancelled") or not start or not end:
        return None

    all_day = bool(raw.get("isAllDay"))
    is_organizer = bool(raw.get("isOrganizer", True))
    organizer = ((raw.get("organizer") or {}).get("emailAddress") or {}).get("address")
    own = account.account_email.lower()
    response = (raw.get("responseStatus") or {}).get("response", "none")
    return CalendarEvent(
        id=raw["id"],
        account_id=account.id,
        account_email=account.account_email,
        provider=account.provider,
        title=raw.get("subject") or "(Sin título)",
        # All-day events keep, like Google's, the day after the last one as their end.
        start=start[:10] if all_day else _graph_instant(start),
        end=end[:10] if all_day else _graph_instant(end),
        all_day=all_day,
        location=(raw.get("location") or {}).get("displayName") or None,
        html_link=raw.get("webLink"),
        editable=is_organizer,
        is_organizer=is_organizer,
        organizer_email=(organizer or account.account_email).lower(),
        # Graph lists the guests apart from the organizer; a guest's copy may include the user.
        guest_count=sum(
            1
            for attendee in raw.get("attendees") or []
            if ((attendee.get("emailAddress") or {}).get("address") or "").lower() != own
        ),
        my_response=None if is_organizer else _MICROSOFT_RESPONSES.get(response, "needs_action"),
    )


def _microsoft_period(start: datetime | date, end: datetime | date) -> dict:
    if isinstance(start, datetime) and isinstance(end, datetime):
        return {
            "isAllDay": False,
            "start": {"dateTime": _graph_utc(start), "timeZone": "UTC"},
            "end": {"dateTime": _graph_utc(end), "timeZone": "UTC"},
        }
    # An all-day event runs from midnight of the first day to midnight of the day after the last.
    return {
        "isAllDay": True,
        "start": {"dateTime": f"{start.isoformat()}T00:00:00", "timeZone": "UTC"},
        "end": {"dateTime": f"{(end + timedelta(days=1)).isoformat()}T00:00:00", "timeZone": "UTC"},
    }


def _graph_utc(value: datetime) -> str:
    return value.astimezone(UTC).replace(tzinfo=None).isoformat()


def _microsoft_changes(
    title: str | None, description: str | None, location: str | None, period: Period | None
) -> dict:
    changes: dict[str, Any] = {}
    if title is not None:
        changes["subject"] = title
    if description is not None:
        changes["body"] = {"contentType": "text", "content": description}
    if location is not None:
        changes["location"] = {"displayName": location}
    if period is not None:
        changes.update(_microsoft_period(*period))
    return changes


def _microsoft_new_event(
    title: str, period: Period, description: str | None, location: str | None
) -> dict:
    return _microsoft_changes(title, description or None, location or None, period)


# --- Provider-neutral operations ---------------------------------------------------


def _to_event(raw: dict, account: ConnectedAccount) -> CalendarEvent | None:
    return _from_microsoft(raw, account) if _is_microsoft(account) else _from_google(raw, account)


def _sort_key(event: CalendarEvent) -> tuple[datetime, bool]:
    # Google gives local offsets and Microsoft UTC, so the instants are compared, not the text.
    if event.all_day:
        return datetime.combine(date.fromisoformat(event.start), time.min, UTC), False
    return datetime.fromisoformat(event.start), True


def _fetch_account_events(
    db: Session, account: ConnectedAccount, time_min: datetime, time_max: datetime
) -> list[dict]:
    client = microsoft if _is_microsoft(account) else google
    return connections.call_provider(
        db, account, lambda token: client.list_events(token, time_min=time_min, time_max=time_max)
    )


def list_events(
    db: Session, *, user_id: uuid.UUID, time_min: datetime, time_max: datetime
) -> CalendarResult:
    """Read the events of every Google and Microsoft account the user has connected.

    A failing account does not prevent the others from being returned; its error is reported
    in the per-account results.
    """
    result = CalendarResult()
    for account in connections.list_user_accounts(db, user_id):
        error: str | None = None
        try:
            raw_events = _fetch_account_events(db, account, time_min, time_max)
            result.events.extend(
                event for raw in raw_events if (event := _to_event(raw, account)) is not None
            )
        except connections.ReauthorizationRequiredError:
            error = "needs_reauth"
        except http.ProviderAPIError:
            error = "provider_unavailable"

        result.accounts.append(
            AccountResult(
                account_id=account.id,
                account_email=account.account_email,
                provider=account.provider,
                status=account.status,
                write_enabled=account.calendar_write_enabled,
                error=error,
            )
        )

    result.events.sort(key=_sort_key)
    return result


def resolve_write_account(
    db: Session, *, user_id: uuid.UUID, account_id: uuid.UUID | None
) -> ConnectedAccount:
    """Return the account a new event goes to: the chosen one, or the only one that can write."""
    if account_id is not None:
        account = connections.get_user_account(db, account_id=account_id, user_id=user_id)
        if account is None:
            raise CalendarAccountNotFoundError
        if not account.calendar_write_enabled:
            raise CalendarPermissionMissingError
        return account

    writable = [
        account
        for account in connections.list_user_accounts(db, user_id)
        if account.calendar_write_enabled
    ]
    if not writable:
        raise CalendarPermissionMissingError
    if len(writable) > 1:
        raise CalendarAccountRequiredError
    return writable[0]


def create_event(
    db: Session,
    account: ConnectedAccount,
    *,
    title: str,
    start: datetime | date,
    end: datetime | date,
    description: str | None = None,
    location: str | None = None,
) -> CalendarEvent:
    """Create an event in the primary calendar of the account.

    `start` and `end` are two instants for a timed event, or the first and last day (both
    included) for an all-day one. No guests are added, so nothing is sent to other people.
    Raises `ReauthorizationRequiredError` or `ProviderAPIError` when the account cannot be
    written.
    """
    period: Period = (start, end)  # type: ignore[assignment]
    if _is_microsoft(account):
        body = _microsoft_new_event(title, period, description, location)
        raw = connections.call_provider(
            db, account, lambda token: microsoft.create_event(token, body)
        )
    else:
        body = _google_new_event(title, period, description, location)
        raw = connections.call_provider(db, account, lambda token: google.create_event(token, body))
    event = _to_event(raw, account)
    if event is None:
        raise http.ProviderAPIError("The provider returned an unexpected event")
    return event


def get_event(db: Session, account: ConnectedAccount, event_id: str) -> CalendarEvent:
    """Read one event of the account's primary calendar."""
    client = microsoft if _is_microsoft(account) else google
    try:
        raw = connections.call_provider(
            db, account, lambda token: client.get_event(token, event_id)
        )
    except http.ProviderNotFoundError as exc:
        raise CalendarEventNotFoundError from exc
    event = _to_event(raw, account)
    if event is None:
        raise CalendarEventNotFoundError
    return event


def update_event(
    db: Session,
    account: ConnectedAccount,
    event_id: str,
    *,
    title: str | None = None,
    description: str | None = None,
    location: str | None = None,
    period: Period | None = None,
) -> CalendarEvent:
    """Change an event of the account's primary calendar (RF11).

    Fields left as None keep their value. Only events the user organizes can be changed; when
    they have guests, the guests are told of the change. Raises `CalendarEventNotFoundError`,
    `CalendarEventNotEditableError`, `ReauthorizationRequiredError` or `ProviderAPIError`.
    """
    current = get_event(db, account, event_id)
    if not current.editable:
        raise CalendarEventNotEditableError

    def patch(token: str) -> dict:
        if _is_microsoft(account):
            changes = _microsoft_changes(title, description, location, period)
            return microsoft.patch_event(token, event_id, changes)
        changes = _google_changes(title, description, location, period)
        return google.patch_event(token, event_id, changes, notify=current.guest_count > 0)

    try:
        raw = connections.call_provider(db, account, patch)
    except http.ProviderNotFoundError as exc:
        raise CalendarEventNotFoundError from exc
    event = _to_event(raw, account)
    if event is None:
        raise http.ProviderAPIError("The provider returned an unexpected event")
    return event


def respond_to_event(
    db: Session,
    account: ConnectedAccount,
    event_id: str,
    *,
    response: str,
    comment: str | None = None,
) -> CalendarEvent:
    """Accept, decline or tentatively accept an invitation; the organizer is told of the answer.

    `response` is accepted, declined or tentative. Raises `CalendarEventNotFoundError`,
    `CalendarNotInvitedError`, `ReauthorizationRequiredError` or `ProviderAPIError`.
    """
    current = get_event(db, account, event_id)
    if current.is_organizer or current.my_response is None:
        raise CalendarNotInvitedError

    try:
        if _is_microsoft(account):
            connections.call_provider(
                db,
                account,
                lambda token: microsoft.respond_to_event(token, event_id, response, comment),
            )
            # A declined Outlook event may leave the calendar, so it is not read again.
            return replace(current, my_response=response)

        raw = connections.call_provider(
            db, account, lambda token: google.get_event(token, event_id)
        )
        attendees = []
        for attendee in raw.get("attendees", []):
            if attendee.get("self"):
                attendee = {**attendee, "responseStatus": response}
                if comment is not None:
                    attendee["comment"] = comment
            attendees.append(attendee)
        updated = connections.call_provider(
            db,
            account,
            # Google replaces the whole list of guests, so every one of them is sent back.
            lambda token: google.patch_event(
                token, event_id, {"attendees": attendees}, notify=True
            ),
        )
    except http.ProviderNotFoundError as exc:
        raise CalendarEventNotFoundError from exc
    event = _to_event(updated, account)
    if event is None:
        raise http.ProviderAPIError("The provider returned an unexpected event")
    return event
