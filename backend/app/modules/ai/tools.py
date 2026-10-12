"""Actions the assistant may propose, and the formats they must comply with (RF13)."""

import uuid
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    EmailStr,
    StringConstraints,
    model_validator,
)

from app.schemas.calendar import EventFields

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]


class _ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ListTasksInput(_ToolInput):
    status: Literal["pending", "completed", "all"]


class GetCalendarEventsInput(_ToolInput):
    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def _check_range(self) -> "GetCalendarEventsInput":
        if self.end <= self.start:
            raise ValueError("end must be after start")
        if (self.end - self.start).days > 62:
            raise ValueError("the range cannot exceed 62 days")
        return self


class ListEmailsInput(_ToolInput):
    query: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None
    unread_only: bool


class GetEmailInput(_ToolInput):
    account_id: uuid.UUID
    message_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class CreateCalendarEventInput(EventFields, _ToolInput):
    # Email of the connected account; may be null when a single one can create events.
    account: EmailStr | None


class CreateTaskInput(_ToolInput):
    title: Title
    description: Description | None
    due_at: AwareDatetime | None


class UpdateTaskInput(_ToolInput):
    task_id: uuid.UUID
    title: Title | None
    description: Description | None
    due_at: AwareDatetime | None
    clear_due_date: bool

    @model_validator(mode="after")
    def _check_changes(self) -> "UpdateTaskInput":
        if self.clear_due_date and self.due_at is not None:
            raise ValueError("due_at and clear_due_date cannot be used together")
        if not self.clear_due_date and all(
            value is None for value in (self.title, self.description, self.due_at)
        ):
            raise ValueError("at least one field must change")
        return self


class SetTaskStatusInput(_ToolInput):
    task_id: uuid.UUID
    status: Literal["pending", "completed"]


class DeleteTaskInput(_ToolInput):
    task_id: uuid.UUID


INPUT_MODELS: dict[str, type[_ToolInput]] = {
    "list_tasks": ListTasksInput,
    "get_calendar_events": GetCalendarEventsInput,
    "list_emails": ListEmailsInput,
    "get_email": GetEmailInput,
    "create_calendar_event": CreateCalendarEventInput,
    "create_task": CreateTaskInput,
    "update_task": UpdateTaskInput,
    "set_task_status": SetTaskStatusInput,
    "delete_task": DeleteTaskInput,
}

# Tools that only read data run immediately; the rest go through the execution mode (RF14).
READ_ONLY_TOOLS = frozenset({"list_tasks", "get_calendar_events", "list_emails", "get_email"})
# Tools whose results carry text written by third parties. Once one has run, every action of
# the same instruction waits for confirmation, whatever the execution mode.
UNTRUSTED_CONTENT_TOOLS = frozenset({"list_emails", "get_email"})
# Irreversible actions ask for confirmation even in automatic mode.
ALWAYS_CONFIRM_TOOLS = frozenset({"delete_task"})

_NULLABLE_STRING = {"anyOf": [{"type": "string"}, {"type": "null"}]}
_ISO_HINT = "ISO 8601 date-time with UTC offset, for example 2026-10-20T15:00:00-03:00."
_DATE_HINT = "ISO 8601 date, for example 2026-10-20."


def _tool(name: str, description: str, properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
    }


TOOLS: list[dict[str, Any]] = [
    _tool(
        "list_tasks",
        "List the user's tasks in the internal task manager, with their ids. Call it before "
        "editing, completing or deleting a task, to obtain its id.",
        {"status": {"type": "string", "enum": ["pending", "completed", "all"]}},
    ),
    _tool(
        "get_calendar_events",
        "Read the events of the user's connected Google calendars between two instants "
        "(at most 62 days apart). The result also lists the accounts and whether events can "
        "be created in each one.",
        {
            "start": {"type": "string", "description": _ISO_HINT},
            "end": {"type": "string", "description": _ISO_HINT},
        },
    ),
    _tool(
        "list_emails",
        "List the most recent messages in the inbox of the user's connected Gmail accounts, "
        "newest first: sender, subject, date, a short snippet and whether each is unread. "
        "Read-only: emails cannot be sent, answered, archived or marked as read.",
        {
            "query": {
                **_NULLABLE_STRING,
                "description": "Optional Gmail search, for example 'from:juan@example.com' or "
                "'newer_than:2d factura'; null for the latest messages.",
            },
            "unread_only": {"type": "boolean", "description": "True to list only unread ones."},
        },
    ),
    _tool(
        "get_email",
        "Read the full text of one email. Call it when the snippet from list_emails is not "
        "enough, for example to summarise a message. Attachments are not available.",
        {
            "account_id": {"type": "string", "description": "account_id from list_emails."},
            "message_id": {"type": "string", "description": "id of the email, from list_emails."},
        },
    ),
    _tool(
        "create_calendar_event",
        "Create an event in the primary Google calendar of one of the user's connected "
        "accounts. A timed event takes start and end; an all-day event takes start_date and "
        "end_date instead. Guests cannot be added, and existing events cannot be edited or "
        "deleted.",
        {
            "title": {"type": "string", "description": "Short title, at most 200 characters."},
            "description": {**_NULLABLE_STRING, "description": "Optional details, or null."},
            "location": {**_NULLABLE_STRING, "description": "Optional place or link, or null."},
            "all_day": {"type": "boolean", "description": "True for an event without hours."},
            "start": {
                **_NULLABLE_STRING,
                "description": f"Start of a timed event; null if all_day. {_ISO_HINT}",
            },
            "end": {
                **_NULLABLE_STRING,
                "description": f"End of a timed event; null if all_day. {_ISO_HINT}",
            },
            "start_date": {
                **_NULLABLE_STRING,
                "description": f"First day of an all-day event; null otherwise. {_DATE_HINT}",
            },
            "end_date": {
                **_NULLABLE_STRING,
                "description": "Last day of an all-day event, included; null for a single day "
                f"or a timed event. {_DATE_HINT}",
            },
            "account": {
                **_NULLABLE_STRING,
                "description": "Email of the connected account to create the event in; null "
                "when the user has a single account that can create events.",
            },
        },
    ),
    _tool(
        "create_task",
        "Create a task in the user's task manager.",
        {
            "title": {"type": "string", "description": "Short title, at most 200 characters."},
            "description": {**_NULLABLE_STRING, "description": "Optional details, or null."},
            "due_at": {
                **_NULLABLE_STRING,
                "description": f"Optional due date, or null. {_ISO_HINT}",
            },
        },
    ),
    _tool(
        "update_task",
        "Change the title, description or due date of an existing task. Pass null for the "
        "fields that do not change.",
        {
            "task_id": {"type": "string", "description": "Id of the task, from list_tasks."},
            "title": {**_NULLABLE_STRING, "description": "New title, or null to keep it."},
            "description": {
                **_NULLABLE_STRING,
                "description": "New description, or null to keep it.",
            },
            "due_at": {
                **_NULLABLE_STRING,
                "description": f"New due date, or null to keep it. {_ISO_HINT}",
            },
            "clear_due_date": {
                "type": "boolean",
                "description": "True to remove the due date; due_at must then be null.",
            },
        },
    ),
    _tool(
        "set_task_status",
        "Mark a task as completed, or reopen it as pending.",
        {
            "task_id": {"type": "string", "description": "Id of the task, from list_tasks."},
            "status": {"type": "string", "enum": ["pending", "completed"]},
        },
    ),
    _tool(
        "delete_task",
        "Permanently delete a task. Always requires the user's confirmation.",
        {"task_id": {"type": "string", "description": "Id of the task, from list_tasks."}},
    ),
]
