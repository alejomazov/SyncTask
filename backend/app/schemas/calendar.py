import uuid
from datetime import date, datetime
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, model_validator

EventTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
EventLocation = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]
EventDescription = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]

MAX_EVENT_DAYS = 31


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
    def _check_period(self) -> "EventFields":
        if self.all_day:
            if self.start is not None or self.end is not None:
                raise ValueError(
                    "an all-day event takes start_date and end_date, not start and end"
                )
            if self.start_date is None:
                raise ValueError("an all-day event needs start_date")
            if self.end_date is not None and self.end_date < self.start_date:
                raise ValueError("end_date cannot be before start_date")
        else:
            if self.start_date is not None or self.end_date is not None:
                raise ValueError("a timed event takes start and end, not start_date and end_date")
            if self.start is None or self.end is None:
                raise ValueError("a timed event needs start and end")
            if self.end <= self.start:
                raise ValueError("end must be after start")
        first, last = self.period
        if (last - first).days > MAX_EVENT_DAYS:
            raise ValueError(f"the event cannot last more than {MAX_EVENT_DAYS} days")
        return self

    @property
    def period(self) -> tuple[datetime, datetime] | tuple[date, date]:
        """First and last instant of a timed event, or first and last day of an all-day one."""
        if self.all_day:
            assert self.start_date is not None
            return self.start_date, self.end_date or self.start_date
        assert self.start is not None and self.end is not None
        return self.start, self.end


class CalendarEventCreate(EventFields):
    model_config = ConfigDict(extra="forbid")

    # May be omitted when a single connected account can create events.
    account_id: uuid.UUID | None = None
