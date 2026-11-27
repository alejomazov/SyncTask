import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, model_validator

EventTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
EventLocation = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]
EventDescription = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]

MAX_EVENT_DAYS = 31

# Google event ids (including the "<id>_<date>" ids of the occurrences of a recurring event)
# and Outlook ids, which are base64 and may contain "=", "+" and "/".
EVENT_ID_PATTERN = r"^[A-Za-z0-9_=+/-]{1,1024}$"

# How the user answered an invitation; None when the user organizes the event.
InvitationResponse = Literal["needs_action", "accepted", "declined", "tentative"]
# The answers the user can give.
ResponseChoice = Literal["accepted", "declined", "tentative"]
ResponseComment = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]


class CalendarEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    account_id: uuid.UUID
    account_email: str
    provider: str
    title: str
    # ISO date (all-day events) or ISO date-time with offset.
    start: str
    end: str
    all_day: bool
    location: str | None
    html_link: str | None
    # Whether SyncTask may edit it: the user organizes it. Guests are told of the changes.
    editable: bool
    is_organizer: bool
    organizer_email: str | None
    # Other people invited; they are notified when the event changes.
    guest_count: int
    my_response: InvitationResponse | None


class CalendarAccountResult(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    account_id: uuid.UUID
    account_email: str
    provider: str
    status: str
    # Whether events can be created in this account.
    write_enabled: bool
    error: str | None


class CalendarEventsResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    events: list[CalendarEventRead]
    accounts: list[CalendarAccountResult]


Period = tuple[datetime, datetime] | tuple[date, date]


def _check_period(
    all_day: bool,
    start: datetime | None,
    end: datetime | None,
    start_date: date | None,
    end_date: date | None,
) -> Period:
    """Validate the timing of an event and return its first and last instant or day."""
    period: Period
    if all_day:
        if start is not None or end is not None:
            raise ValueError("an all-day event takes start_date and end_date, not start and end")
        if start_date is None:
            raise ValueError("an all-day event needs start_date")
        if end_date is not None and end_date < start_date:
            raise ValueError("end_date cannot be before start_date")
        period = (start_date, end_date or start_date)
    else:
        if start_date is not None or end_date is not None:
            raise ValueError("a timed event takes start and end, not start_date and end_date")
        if start is None or end is None:
            raise ValueError("a timed event needs start and end")
        if end <= start:
            raise ValueError("end must be after start")
        period = (start, end)
    first, last = period
    if (last - first).days > MAX_EVENT_DAYS:
        raise ValueError(f"the event cannot last more than {MAX_EVENT_DAYS} days")
    return period


class EventFields(BaseModel):
    """What defines a new event: a timed one (start, end) or an all-day one (dates)."""

    title: EventTitle
    description: EventDescription | None = None
    location: EventLocation | None = None
    all_day: bool
    # Timed events.
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    # All-day events; end_date is the last day, included, and defaults to start_date.
    start_date: date | None = None
    end_date: date | None = None

    @model_validator(mode="after")
    def _check(self) -> "EventFields":
        _check_period(self.all_day, self.start, self.end, self.start_date, self.end_date)
        return self

    @property
    def period(self) -> Period:
        """First and last instant of a timed event, or first and last day of an all-day one."""
        return _check_period(self.all_day, self.start, self.end, self.start_date, self.end_date)


class EventChanges(BaseModel):
    """Changes to an existing event (RF11). Fields left as None keep their current value.

    The timing is replaced as a whole: `all_day` is None to keep it, or says which of the
    period fields describe the new one, with the same rules as a new event. An empty
    description or location removes it.
    """

    title: EventTitle | None = None
    description: EventDescription | None = None
    location: EventLocation | None = None
    all_day: bool | None = None
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    start_date: date | None = None
    end_date: date | None = None

    @model_validator(mode="after")
    def _check(self) -> "EventChanges":
        if self.all_day is None:
            if any(v is not None for v in (self.start, self.end, self.start_date, self.end_date)):
                raise ValueError("all_day is required to change the start or the end")
            if all(v is None for v in (self.title, self.description, self.location)):
                raise ValueError("at least one field must change")
        else:
            _check_period(self.all_day, self.start, self.end, self.start_date, self.end_date)
        return self

    @property
    def period(self) -> Period | None:
        """The new timing, or None when it does not change."""
        if self.all_day is None:
            return None
        return _check_period(self.all_day, self.start, self.end, self.start_date, self.end_date)


class CalendarEventCreate(EventFields):
    model_config = ConfigDict(extra="forbid")

    # May be omitted when a single connected account can create events.
    account_id: uuid.UUID | None = None


class CalendarEventUpdate(EventChanges):
    model_config = ConfigDict(extra="forbid")


class EventResponseFields(BaseModel):
    """Answer to an invitation; the organizer is told of it."""

    response: ResponseChoice
    comment: ResponseComment | None = None


class CalendarEventResponse(EventResponseFields):
    model_config = ConfigDict(extra="forbid")
