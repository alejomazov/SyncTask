import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.integrations.http import ProviderAPIError
from app.modules.audit import service as audit
from app.modules.audit.actions import AuditAction
from app.modules.auth.dependencies import CurrentUser
from app.schemas.calendar import (
    EVENT_ID_PATTERN,
    CalendarEventCreate,
    CalendarEventRead,
    CalendarEventResponse,
    CalendarEventsResponse,
    CalendarEventUpdate,
)
from app.services import calendar
from app.services.connections import ReauthorizationRequiredError, as_utc

router = APIRouter(prefix="/calendar", tags=["calendar"])

DbSession = Annotated[Session, Depends(get_db)]

# Outlook ids may contain "/", so the routes take the id as the rest of the path.
EventId = Annotated[str, Path(pattern=EVENT_ID_PATTERN)]

DEFAULT_RANGE = timedelta(days=7)
MAX_RANGE = timedelta(days=62)


@router.get("/events", response_model=CalendarEventsResponse)
def list_events(
    db: DbSession,
    user: CurrentUser,
    time_min: Annotated[datetime | None, Query(alias="from")] = None,
    time_max: Annotated[datetime | None, Query(alias="to")] = None,
) -> calendar.CalendarResult:
    start = as_utc(time_min) if time_min else datetime.now(UTC)
    end = as_utc(time_max) if time_max else start + DEFAULT_RANGE
    if end <= start:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "'to' must be after 'from'")
    if end - start > MAX_RANGE:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"Range cannot exceed {MAX_RANGE.days} days"
        )

    return calendar.list_events(db, user_id=user.id, time_min=start, time_max=end)


@router.post("/events", response_model=CalendarEventRead, status_code=status.HTTP_201_CREATED)
def create_event(
    payload: CalendarEventCreate, request: Request, db: DbSession, user: CurrentUser
) -> calendar.CalendarEvent:
    try:
        account = calendar.resolve_write_account(db, user_id=user.id, account_id=payload.account_id)
    except calendar.CalendarAccountNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Account not found") from exc
    except calendar.CalendarAccountRequiredError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "account_required") from exc
    except calendar.CalendarPermissionMissingError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "missing_permission") from exc

    start, end = payload.period
    try:
        event = calendar.create_event(
            db,
            account,
            title=payload.title,
            start=start,
            end=end,
            description=payload.description,
            location=payload.location,
        )
    except ReauthorizationRequiredError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "needs_reauth") from exc
    except ProviderAPIError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "provider_unavailable") from exc

    audit.record(
        db,
        AuditAction.CALENDAR_EVENT_CREATED,
        actor_id=user.id,
        target_type="connected_account",
        target_id=account.id,
        detail={"title": event.title, "account": account.account_email},
        ip_address=request.client.host if request.client else None,
    )
    return event


@router.patch("/events/{account_id}/{event_id:path}", response_model=CalendarEventRead)
def update_event(
    account_id: uuid.UUID,
    event_id: EventId,
    payload: CalendarEventUpdate,
    request: Request,
    db: DbSession,
    user: CurrentUser,
) -> calendar.CalendarEvent:
    """Change the title, timing, place or description of an event (RF11)."""
    try:
        account = calendar.resolve_write_account(db, user_id=user.id, account_id=account_id)
    except calendar.CalendarAccountNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Account not found") from exc
    except calendar.CalendarPermissionMissingError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "missing_permission") from exc

    try:
        event = calendar.update_event(
            db,
            account,
            event_id,
            title=payload.title,
            description=payload.description,
            location=payload.location,
            period=payload.period,
        )
    except calendar.CalendarEventNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event_not_found") from exc
    except calendar.CalendarEventNotEditableError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "event_not_editable") from exc
    except ReauthorizationRequiredError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "needs_reauth") from exc
    except ProviderAPIError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "provider_unavailable") from exc

    audit.record(
        db,
        AuditAction.CALENDAR_EVENT_UPDATED,
        actor_id=user.id,
        target_type="connected_account",
        target_id=account.id,
        detail={"title": event.title, "account": account.account_email, "event_id": event_id},
        ip_address=request.client.host if request.client else None,
    )
    return event


@router.post("/events/{account_id}/{event_id:path}/response", response_model=CalendarEventRead)
def respond_to_event(
    account_id: uuid.UUID,
    event_id: EventId,
    payload: CalendarEventResponse,
    request: Request,
    db: DbSession,
    user: CurrentUser,
) -> calendar.CalendarEvent:
    """Accept, decline or tentatively accept an invitation; the organizer is told."""
    try:
        account = calendar.resolve_write_account(db, user_id=user.id, account_id=account_id)
    except calendar.CalendarAccountNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Account not found") from exc
    except calendar.CalendarPermissionMissingError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "missing_permission") from exc

    try:
        event = calendar.respond_to_event(
            db, account, event_id, response=payload.response, comment=payload.comment
        )
    except calendar.CalendarEventNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "event_not_found") from exc
    except calendar.CalendarNotInvitedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "not_invited") from exc
    except ReauthorizationRequiredError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "needs_reauth") from exc
    except ProviderAPIError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "provider_unavailable") from exc

    audit.record(
        db,
        AuditAction.CALENDAR_INVITATION_RESPONDED,
        actor_id=user.id,
        target_type="connected_account",
        target_id=account.id,
        detail={
            "title": event.title,
            "account": account.account_email,
            "event_id": event_id,
            "response": payload.response,
        },
        ip_address=request.client.host if request.client else None,
    )
    return event
