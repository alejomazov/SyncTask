import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from app.integrations.google import client as google
from app.models.connected_account import ConnectedAccount, Provider
from app.services import connections


class CalendarAccountNotFoundError(Exception):
    """The account does not exist or belongs to another user."""


class CalendarAccountRequiredError(Exception):
    """Several accounts can create events and none was chosen."""


class CalendarPermissionMissingError(Exception):
    """No account, or not the chosen one, has the permission to create events."""


class CalendarEventNotFoundError(Exception):
    """The event does not exist in the account, or was cancelled."""


class CalendarEventNotEditableError(Exception):
    """The event has other guests or another organizer, so SyncTask does not change it."""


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
    editable: bool = False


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


def _is_editable(raw: dict) -> bool:
    """Only events the user organizes alone are changed: editing a shared meeting would
    change it for the other guests too, without telling them."""
    # Google only sends "self" when it is true; an event without organizer is the user's own.
    organizer = raw.get("organizer")
    if organizer is not None and not organizer.get("self"):
        return False
    return all(attendee.get("self") for attendee in raw.get("attendees", []))


def _to_event(raw: dict, account: ConnectedAccount) -> CalendarEvent | None:
    start, end = raw.get("start", {}), raw.get("end", {})
    all_day = "date" in start
    start_value = start.get("date") or start.get("dateTime")
    end_value = end.get("date") or end.get("dateTime")
    if raw.get("status") == "cancelled" or not start_value or not end_value:
        return None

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
        editable=_is_editable(raw),
    )


def _fetch_account_events(
    db: Session, account: ConnectedAccount, time_min: datetime, time_max: datetime
) -> list[dict]:
    return connections.call_google(
        db, account, lambda token: google.list_events(token, time_min=time_min, time_max=time_max)
    )


def list_events(
    db: Session, *, user_id: uuid.UUID, time_min: datetime, time_max: datetime
) -> CalendarResult:
    """Read the events of every Google account the user has connected.

    A failing account does not prevent the others from being returned; its error is reported
    in the per-account results.
    """
    result = CalendarResult()
    for account in connections.list_user_accounts(db, user_id):
        if account.provider != Provider.GOOGLE.value:
            continue

        error: str | None = None
        try:
            raw_events = _fetch_account_events(db, account, time_min, time_max)
            result.events.extend(
                event for raw in raw_events if (event := _to_event(raw, account)) is not None
            )
        except connections.ReauthorizationRequiredError:
            error = "needs_reauth"
        except google.GoogleError:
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

    result.events.sort(key=lambda event: (event.start[:10], not event.all_day, event.start))
    return result


def resolve_write_account(
    db: Session, *, user_id: uuid.UUID, account_id: uuid.UUID | None
) -> ConnectedAccount:
    """Return the account a new event goes to: the chosen one, or the only one that can write."""
    if account_id is not None:
        account = connections.get_user_account(db, account_id=account_id, user_id=user_id)
        if account is None or account.provider != Provider.GOOGLE.value:
            raise CalendarAccountNotFoundError
        if not account.calendar_write_enabled:
            raise CalendarPermissionMissingError
        return account

    writable = [
        account
        for account in connections.list_user_accounts(db, user_id)
        if account.provider == Provider.GOOGLE.value and account.calendar_write_enabled
    ]
    if not writable:
        raise CalendarPermissionMissingError
    if len(writable) > 1:
        raise CalendarAccountRequiredError
    return writable[0]


def _period_body(start: datetime | date, end: datetime | date) -> dict:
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


def _event_body(
    title: str,
    start: datetime | date,
    end: datetime | date,
    description: str | None,
    location: str | None,
) -> dict:
    period = {
        key: {k: v for k, v in value.items() if v is not None}
        for key, value in _period_body(start, end).items()
    }
    body: dict = {"summary": title, **period}
    if description:
        body["description"] = description
    if location:
        body["location"] = location
    return body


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
    Raises `ReauthorizationRequiredError` or `GoogleError` when the account cannot be written.
    """
    body = _event_body(title, start, end, description, location)
    raw = connections.call_google(db, account, lambda token: google.create_event(token, body))
    event = _to_event(raw, account)
    if event is None:
        raise google.GoogleError("Google returned an unexpected event")
    return event


def get_event(db: Session, account: ConnectedAccount, event_id: str) -> CalendarEvent:
    """Read one event of the account's primary calendar."""
    try:
        raw = connections.call_google(db, account, lambda token: google.get_event(token, event_id))
    except google.GoogleNotFoundError as exc:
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
    period: tuple[datetime, datetime] | tuple[date, date] | None = None,
) -> CalendarEvent:
    """Change an event of the account's primary calendar (RF11).

    Fields left as None keep their value. Only events the user organizes alone can be changed,
    and Google is asked not to notify anyone. Raises `CalendarEventNotFoundError`,
    `CalendarEventNotEditableError`, `ReauthorizationRequiredError` or `GoogleError`.
    """
    if not get_event(db, account, event_id).editable:
        raise CalendarEventNotEditableError

    changes: dict = {}
    if title is not None:
        changes["summary"] = title
    if description is not None:
        changes["description"] = description
    if location is not None:
        changes["location"] = location
    if period is not None:
        changes.update(_period_body(*period))

    try:
        raw = connections.call_google(
            db, account, lambda token: google.patch_event(token, event_id, changes)
        )
    except google.GoogleNotFoundError as exc:
        raise CalendarEventNotFoundError from exc
    event = _to_event(raw, account)
    if event is None:
        raise google.GoogleError("Google returned an unexpected event")
    return event
