import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.integrations.http import ProviderAPIError
from app.modules.audit import service as audit
from app.modules.audit.actions import AuditAction
from app.modules.auth.dependencies import CurrentUser
from app.schemas.mail import (
    MESSAGE_ID_PATTERN,
    MailMessageDetail,
    MailMessagesResponse,
    MailReply,
    MailSend,
    MailSentRead,
    MailUnreadSummary,
)
from app.services import mail
from app.services.connections import ReauthorizationRequiredError

router = APIRouter(prefix="/mail", tags=["mail"])

DbSession = Annotated[Session, Depends(get_db)]

DEFAULT_LIMIT = 10
MAX_LIMIT = 25


@router.get("/messages", response_model=MailMessagesResponse)
def list_messages(
    db: DbSession,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    unread: bool = False,
) -> mail.MailResult:
    return mail.list_messages(db, user_id=user.id, limit=limit, unread_only=unread)


@router.get("/unread", response_model=MailUnreadSummary)
def unread_summary(
    db: DbSession,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = MAX_LIMIT,
) -> mail.UnreadSummary:
    return mail.unread_summary(db, user_id=user.id, limit=limit)


# Outlook ids may contain "/", so the id takes the rest of the path.
@router.get("/messages/{account_id}/{message_id:path}", response_model=MailMessageDetail)
def get_message(
    account_id: uuid.UUID,
    message_id: Annotated[str, Path(pattern=MESSAGE_ID_PATTERN)],
    db: DbSession,
    user: CurrentUser,
) -> mail.MailMessage:
    try:
        return mail.get_message(db, user_id=user.id, account_id=account_id, message_id=message_id)
    except mail.MailAccountNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Connected account not found") from None
    except mail.MailMessageNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Message not found") from None
    except mail.MailPermissionMissingError:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The account has no permission to read mail"
        ) from None
    except ReauthorizationRequiredError:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The account has to be connected again"
        ) from None
    except ProviderAPIError:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "The mail service is not available right now"
        ) from None


def _send_errors(exc: Exception) -> HTTPException:
    """The HTTP answer to an email that could not be sent."""
    known: dict[type[Exception], tuple[int, str]] = {
        mail.MailAccountNotFoundError: (status.HTTP_404_NOT_FOUND, "Account not found"),
        mail.MailMessageNotFoundError: (status.HTTP_404_NOT_FOUND, "message_not_found"),
        mail.MailAccountRequiredError: (status.HTTP_422_UNPROCESSABLE_CONTENT, "account_required"),
        mail.MailSendPermissionMissingError: (status.HTTP_409_CONFLICT, "missing_permission"),
        mail.MailPermissionMissingError: (status.HTTP_409_CONFLICT, "missing_permission"),
        mail.MailNoRecipientsError: (status.HTTP_422_UNPROCESSABLE_CONTENT, "no_recipients"),
        mail.MailRateLimitedError: (status.HTTP_429_TOO_MANY_REQUESTS, "send_limit_reached"),
        ReauthorizationRequiredError: (status.HTTP_409_CONFLICT, "needs_reauth"),
    }
    for error, (code, detail) in known.items():
        if isinstance(exc, error):
            return HTTPException(code, detail)
    return HTTPException(status.HTTP_502_BAD_GATEWAY, "provider_unavailable")


_SEND_ERRORS = (
    mail.MailAccountNotFoundError,
    mail.MailMessageNotFoundError,
    mail.MailAccountRequiredError,
    mail.MailSendPermissionMissingError,
    mail.MailPermissionMissingError,
    mail.MailNoRecipientsError,
    mail.MailRateLimitedError,
    ReauthorizationRequiredError,
    ProviderAPIError,
)


def _audit_sent(
    db: Session, action: AuditAction, request: Request, user_id: uuid.UUID, sent: mail.SentMail
) -> None:
    # The text of the email is not kept, only who it went to.
    audit.record(
        db,
        action,
        actor_id=user_id,
        target_type="connected_account",
        target_id=sent.account_id,
        detail={
            "account": sent.account_email,
            "to": sent.to,
            "cc": sent.cc,
            "subject": sent.subject,
        },
        ip_address=request.client.host if request.client else None,
    )


@router.post("/messages", response_model=MailSentRead, status_code=status.HTTP_201_CREATED)
def send_message(
    payload: MailSend, request: Request, db: DbSession, user: CurrentUser
) -> mail.SentMail:
    """Send a new plain-text email from one of the user's accounts."""
    try:
        account = mail.resolve_send_account(db, user_id=user.id, account_id=payload.account_id)
        sent = mail.send_message(
            db,
            account,
            to=[str(a) for a in payload.to],
            cc=[str(a) for a in payload.cc],
            subject=payload.subject,
            body=payload.body,
        )
    except _SEND_ERRORS as exc:
        raise _send_errors(exc) from None
    _audit_sent(db, AuditAction.MAIL_SENT, request, user.id, sent)
    return sent


@router.post(
    "/messages/{account_id}/{message_id:path}/reply",
    response_model=MailSentRead,
    status_code=status.HTTP_201_CREATED,
)
def reply_to_message(
    account_id: uuid.UUID,
    message_id: Annotated[str, Path(pattern=MESSAGE_ID_PATTERN)],
    payload: MailReply,
    request: Request,
    db: DbSession,
    user: CurrentUser,
) -> mail.SentMail:
    """Answer an email of the inbox, to its sender or to everyone in the conversation."""
    try:
        account = mail.resolve_send_account(db, user_id=user.id, account_id=account_id)
        sent = mail.reply_to_message(
            db, account, message_id, body=payload.body, reply_all=payload.reply_all
        )
    except _SEND_ERRORS as exc:
        raise _send_errors(exc) from None
    _audit_sent(db, AuditAction.MAIL_REPLIED, request, user.id, sent)
    return sent
