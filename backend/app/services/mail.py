import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parseaddr
from typing import Any
from urllib.parse import quote

from sqlalchemy.orm import Session

from app.integrations import http
from app.integrations.google import client as google
from app.integrations.microsoft import client as microsoft
from app.models.connected_account import ConnectedAccount, Provider
from app.services import connections


class MailAccountNotFoundError(Exception):
    """The account does not exist or belongs to another user."""


class MailPermissionMissingError(Exception):
    """The account was connected without the permission to read mail."""


class MailMessageNotFoundError(Exception):
    """The message does not exist in the account."""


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


@dataclass
class AccountResult:
    account_id: uuid.UUID
    account_email: str
    provider: str
    status: str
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
