"""Mail of the user's connected Gmail and Outlook accounts: read the inbox, send and reply."""

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from typing import Any
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.integrations import http
from app.integrations.google import client as google
from app.integrations.microsoft import client as microsoft
from app.models.audit_log import AuditLog
from app.models.connected_account import ConnectedAccount, Provider
from app.modules.audit.actions import AuditAction
from app.services import connections

# A sent email cannot be taken back: this caps what a mistake, or a misled assistant, can send.
MAX_SENT_PER_HOUR = 20
_SENT_ACTIONS = (AuditAction.MAIL_SENT.value, AuditAction.MAIL_REPLIED.value)
_REPLY_PREFIXES = ("re:", "rv:", "aw:")


class MailAccountNotFoundError(Exception):
    """The account does not exist or belongs to another user."""


class MailPermissionMissingError(Exception):
    """The account was connected without the permission to read mail."""


class MailMessageNotFoundError(Exception):
    """The message does not exist in the account."""


class MailSendPermissionMissingError(Exception):
    """No account, or not the chosen one, has the permission to send mail."""


class MailAccountRequiredError(Exception):
    """Several accounts can send mail and none was chosen."""


class MailRateLimitedError(Exception):
    """The user already sent the most emails allowed in an hour."""


class MailNoRecipientsError(Exception):
    """The message to answer has no address to reply to."""


@dataclass
class MailMessage:
    id: str
    account_id: uuid.UUID
    account_email: str
    provider: str
    sender_name: str
    sender_email: str
    recipients: str
    subject: str
    snippet: str
    received_at: datetime
    unread: bool
    html_link: str
    body: str | None = None
    body_truncated: bool = False
    # Needed to answer; only filled when one message is read.
    thread_id: str = ""
    to_addresses: tuple[str, ...] = ()
    cc_addresses: tuple[str, ...] = ()
    reply_to: str = ""
    rfc_message_id: str = ""
    references: str = ""


@dataclass
class SentMail:
    account_id: uuid.UUID
    account_email: str
    to: list[str]
    cc: list[str]
    subject: str


@dataclass
class AccountResult:
    account_id: uuid.UUID
    account_email: str
    provider: str
    status: str
    send_enabled: bool = False
    error: str | None = None


@dataclass
class MailResult:
    messages: list[MailMessage] = field(default_factory=list)
    accounts: list[AccountResult] = field(default_factory=list)


@dataclass
class UnreadSummary:
    count: int = 0
    latest: MailMessage | None = None
    accounts: list[AccountResult] = field(default_factory=list)


def _from_gmail(raw: google.GmailMessage, account: ConnectedAccount) -> MailMessage:
    name, address = parseaddr(raw.sender)
    return MailMessage(
        id=raw.id,
        account_id=account.id,
        account_email=account.account_email,
        provider=account.provider,
        sender_name=name or address or raw.sender,
        sender_email=address,
        recipients=raw.recipients,
        subject=raw.subject or "(Sin asunto)",
        snippet=raw.snippet,
        received_at=datetime.fromtimestamp(raw.received_at_ms / 1000, UTC),
        unread=raw.unread,
        html_link=(
            f"https://mail.google.com/mail/?authuser={quote(account.account_email)}"
            f"#all/{raw.thread_id}"
        ),
        body=raw.body,
        body_truncated=raw.body_truncated,
        thread_id=raw.thread_id,
        to_addresses=raw.to_addresses,
        cc_addresses=raw.cc_addresses,
        reply_to=raw.reply_to,
        rfc_message_id=raw.rfc_message_id,
        references=raw.references,
    )


def _from_outlook(raw: microsoft.OutlookMessage, account: ConnectedAccount) -> MailMessage:
    return MailMessage(
        id=raw.id,
        account_id=account.id,
        account_email=account.account_email,
        provider=account.provider,
        sender_name=raw.sender_name or raw.sender_email,
        sender_email=raw.sender_email,
        recipients=raw.recipients,
        subject=raw.subject or "(Sin asunto)",
        snippet=raw.snippet,
        received_at=raw.received_at,
        unread=raw.unread,
        html_link=raw.web_link,
        body=raw.body,
        body_truncated=raw.body_truncated,
        to_addresses=raw.to_addresses,
        cc_addresses=raw.cc_addresses,
        reply_to=raw.reply_to,
    )


def _to_message(
    raw: google.GmailMessage | microsoft.OutlookMessage, account: ConnectedAccount
) -> MailMessage:
    if isinstance(raw, microsoft.OutlookMessage):
        return _from_outlook(raw, account)
    return _from_gmail(raw, account)


def _client(account: ConnectedAccount) -> Any:
    return microsoft if account.provider == Provider.MICROSOFT.value else google


def _read_accounts(
    db: Session, user_id: uuid.UUID, read: Callable[[ConnectedAccount, str], None]
) -> list[AccountResult]:
    """Run `read` on every Google and Microsoft account of the user that allows reading mail.

    A failing account does not stop the others; its error is reported in the results.
    """
    results = []
    for account in connections.list_user_accounts(db, user_id):
        error: str | None = None
        if not account.mail_enabled:
            error = "missing_permission"
        else:
            try:
                connections.call_provider(db, account, lambda token, a=account: read(a, token))
            except connections.ReauthorizationRequiredError:
                error = "needs_reauth"
            except http.ProviderAPIError:
                error = "provider_unavailable"

        results.append(
            AccountResult(
                account_id=account.id,
                account_email=account.account_email,
                provider=account.provider,
                status=account.status,
                send_enabled=account.mail_send_enabled,
                error=error,
            )
        )
    return results


def list_messages(
    db: Session,
    *,
    user_id: uuid.UUID,
    limit: int,
    unread_only: bool = False,
    query: str | None = None,
) -> MailResult:
    """Read the most recent inbox messages of every account the user has connected.

    Messages are read on demand and never stored. A failing account does not prevent the
    others from being returned; its error is reported in the per-account results.
    """
    result = MailResult()

    def read(account: ConnectedAccount, token: str) -> None:
        found = _client(account).list_messages(
            token, max_results=limit, unread_only=unread_only, query=query
        )
        result.messages.extend(_to_message(raw, account) for raw in found)

    result.accounts = _read_accounts(db, user_id, read)
    result.messages.sort(key=lambda message: message.received_at, reverse=True)
    del result.messages[limit:]
    return result


def unread_summary(db: Session, *, user_id: uuid.UUID, limit: int) -> UnreadSummary:
    """Count the unread inbox messages of the user's accounts, up to `limit`.

    Only the newest unread message is read, so this costs two requests per account however
    many messages are unread.
    """
    summary = UnreadSummary()

    def read(account: ConnectedAccount, token: str) -> None:
        count, raw = _client(account).count_unread(token, max_results=limit)
        summary.count += count
        if raw is None:
            return
        latest = _to_message(raw, account)
        if summary.latest is None or latest.received_at > summary.latest.received_at:
            summary.latest = latest

    summary.accounts = _read_accounts(db, user_id, read)
    summary.count = min(summary.count, limit)
    return summary


def get_message(
    db: Session, *, user_id: uuid.UUID, account_id: uuid.UUID, message_id: str
) -> MailMessage:
    """Read one message with its text.

    Raises `ReauthorizationRequiredError` or `ProviderAPIError` when the account cannot be read.
    """
    account = connections.get_user_account(db, account_id=account_id, user_id=user_id)
    if account is None:
        raise MailAccountNotFoundError
    if not account.mail_enabled:
        raise MailPermissionMissingError
    try:
        raw = connections.call_provider(
            db, account, lambda token: _client(account).get_message(token, message_id)
        )
    except http.ProviderNotFoundError as exc:
        raise MailMessageNotFoundError from exc
    return _to_message(raw, account)


# --- Sending ---------------------------------------------------------------------------


def resolve_send_account(
    db: Session, *, user_id: uuid.UUID, account_id: uuid.UUID | None
) -> ConnectedAccount:
    """Return the account an email goes out from: the chosen one, or the only one that can send."""
    if account_id is not None:
        account = connections.get_user_account(db, account_id=account_id, user_id=user_id)
        if account is None:
            raise MailAccountNotFoundError
        if not account.mail_send_enabled:
            raise MailSendPermissionMissingError
        return account

    senders = [a for a in connections.list_user_accounts(db, user_id) if a.mail_send_enabled]
    if not senders:
        raise MailSendPermissionMissingError
    if len(senders) > 1:
        raise MailAccountRequiredError
    return senders[0]


def sent_last_hour(db: Session, user_id: uuid.UUID) -> int:
    since = datetime.now(UTC) - timedelta(hours=1)
    query = select(func.count()).where(
        AuditLog.actor_id == user_id,
        AuditLog.action.in_(_SENT_ACTIONS),
        AuditLog.created_at >= since,
    )
    return db.scalar(query) or 0


def _check_quota(db: Session, user_id: uuid.UUID) -> None:
    if sent_last_hour(db, user_id) >= MAX_SENT_PER_HOUR:
        raise MailRateLimitedError


def _unique(addresses: Sequence[str], leave_out: set[str]) -> list[str]:
    seen = set(leave_out)
    found = []
    for address in addresses:
        key = address.lower()
        if key and key not in seen:
            seen.add(key)
            found.append(address)
    return found


def send_message(
    db: Session,
    account: ConnectedAccount,
    *,
    to: Sequence[str],
    cc: Sequence[str] = (),
    subject: str,
    body: str,
) -> SentMail:
    """Send a new plain-text email from the account.

    Raises `MailSendPermissionMissingError`, `MailRateLimitedError`,
    `ReauthorizationRequiredError` or `ProviderAPIError`.
    """
    if not account.mail_send_enabled:
        raise MailSendPermissionMissingError
    _check_quota(db, account.user_id)
    to = _unique(to, set())
    cc = _unique(cc, {address.lower() for address in to})

    if account.provider == Provider.MICROSOFT.value:
        connections.call_provider(
            db,
            account,
            lambda token: microsoft.send_mail(token, to=to, cc=cc, subject=subject, body=body),
        )
    else:
        connections.call_provider(
            db,
            account,
            lambda token: google.send_message(
                token, sender=account.account_email, to=to, cc=cc, subject=subject, body=body
            ),
        )
    return SentMail(account.id, account.account_email, to, cc, subject)


def reply_recipients(
    message: MailMessage, own_email: str, *, reply_all: bool
) -> tuple[list[str], list[str]]:
    """Who an answer goes to: the sender (or its reply-to address) and, to all, the rest."""
    own = own_email.lower()
    to = _unique([message.reply_to or message.sender_email], {own})
    if not reply_all:
        return to, []
    cc = _unique([*message.to_addresses, *message.cc_addresses], {own, *(a.lower() for a in to)})
    return to, cc


def reply_subject(subject: str) -> str:
    if subject.lower().startswith(_REPLY_PREFIXES):
        return subject
    return f"Re: {subject}"


def reply_to_message(
    db: Session,
    account: ConnectedAccount,
    message_id: str,
    *,
    body: str,
    reply_all: bool = False,
) -> SentMail:
    """Answer an email of the account's inbox in its conversation.

    Raises `MailSendPermissionMissingError`, `MailPermissionMissingError`,
    `MailMessageNotFoundError`, `MailNoRecipientsError`, `MailRateLimitedError`,
    `ReauthorizationRequiredError` or `ProviderAPIError`.
    """
    if not account.mail_send_enabled:
        raise MailSendPermissionMissingError
    original = get_message(
        db, user_id=account.user_id, account_id=account.id, message_id=message_id
    )
    to, cc = reply_recipients(original, account.account_email, reply_all=reply_all)
    if not to:
        raise MailNoRecipientsError
    _check_quota(db, account.user_id)
    subject = reply_subject(original.subject)

    try:
        if account.provider == Provider.MICROSOFT.value:
            connections.call_provider(
                db,
                account,
                lambda token: microsoft.reply_to_message(
                    token, message_id, body=body, reply_all=reply_all
                ),
            )
        else:
            connections.call_provider(
                db,
                account,
                lambda token: google.send_message(
                    token,
                    sender=account.account_email,
                    to=to,
                    cc=cc,
                    subject=subject,
                    body=body,
                    thread_id=original.thread_id or None,
                    in_reply_to=original.rfc_message_id or None,
                    references=original.references or None,
                ),
            )
    except http.ProviderNotFoundError as exc:
        raise MailMessageNotFoundError from exc
    return SentMail(account.id, account.account_email, to, cc, subject)
