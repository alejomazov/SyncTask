import secrets
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import jwt
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import crypto
from app.core.config import get_settings
from app.integrations import http
from app.integrations.google import client as google
from app.integrations.microsoft import client as microsoft
from app.models.connected_account import ConnectedAccount, ConnectionStatus, Provider

_STATE_TTL = timedelta(minutes=10)
_EXPIRY_MARGIN = timedelta(seconds=60)


class AccountConnectionError(Exception):
    """The account could not be connected."""


class PermissionNotGrantedError(AccountConnectionError):
    """The user did not grant the calendar permission."""


class ReauthorizationRequiredError(Exception):
    """The stored credentials are no longer valid; the user has to connect again."""


def as_utc(value: datetime) -> datetime:
    # SQLite returns naive datetimes even for timezone-aware columns.
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# --- OAuth state -----------------------------------------------------------------


def _state_purpose(provider: Provider) -> str:
    return f"{provider.value}_oauth"


def create_oauth_state(user_id: uuid.UUID, provider: Provider = Provider.GOOGLE) -> str:
    settings = get_settings()
    payload = {
        "sub": str(user_id),
        "purpose": _state_purpose(provider),
        "nonce": secrets.token_urlsafe(16),
        "exp": datetime.now(UTC) + _STATE_TTL,
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def is_valid_oauth_state(
    state: str, user_id: uuid.UUID, provider: Provider = Provider.GOOGLE
) -> bool:
    """True only if the state was issued by this server, for this same user and provider, and
    has not expired."""
    settings = get_settings()
    try:
        payload = jwt.decode(state, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
    except jwt.InvalidTokenError:
        return False
    return payload.get("purpose") == _state_purpose(provider) and payload.get("sub") == str(user_id)


# --- Connecting and disconnecting ------------------------------------------------


def connect_google_account(db: Session, *, user_id: uuid.UUID, code: str) -> ConnectedAccount:
    try:
        tokens = google.exchange_code(code)
        if google.CALENDAR_READONLY_SCOPE not in tokens.scope.split():
            google.revoke_token(tokens.access_token)
            raise PermissionNotGrantedError
        account_email = google.get_account_email(tokens.access_token)
    except google.GoogleError as exc:
        raise AccountConnectionError(str(exc)) from exc
    return _save_account(db, user_id, Provider.GOOGLE, account_email, tokens)


def connect_microsoft_account(db: Session, *, user_id: uuid.UUID, code: str) -> ConnectedAccount:
    try:
        tokens = microsoft.exchange_code(code)
        granted = tokens.scope.split()
        if not {microsoft.CALENDAR_READ_SCOPE, microsoft.CALENDAR_WRITE_SCOPE} & set(granted):
            # Microsoft has no endpoint to revoke a single token; it is simply not stored.
            raise PermissionNotGrantedError
        account_email = microsoft.get_account_email(tokens.access_token)
    except microsoft.MicrosoftError as exc:
        raise AccountConnectionError(str(exc)) from exc
    return _save_account(db, user_id, Provider.MICROSOFT, account_email, tokens)


def _save_account(
    db: Session,
    user_id: uuid.UUID,
    provider: Provider,
    account_email: str,
    tokens: http.TokenResponse,
) -> ConnectedAccount:
    """Store the tokens of a newly authorized account, or of one connected again."""
    account = db.scalar(
        select(ConnectedAccount).where(
            ConnectedAccount.user_id == user_id,
            ConnectedAccount.provider == provider.value,
            ConnectedAccount.account_email == account_email,
        )
    )
    if account is None:
        if tokens.refresh_token is None:
            raise AccountConnectionError(f"{provider.value} did not return a refresh token")
        account = ConnectedAccount(
            user_id=user_id, provider=provider.value, account_email=account_email
        )
        db.add(account)

    _store_tokens(account, tokens)
    account.status = ConnectionStatus.ACTIVE.value
    db.commit()
    db.refresh(account)
    return account


def _store_tokens(account: ConnectedAccount, tokens: http.TokenResponse) -> None:
    account.access_token_encrypted = crypto.encrypt(tokens.access_token)
    if tokens.refresh_token:
        account.refresh_token_encrypted = crypto.encrypt(tokens.refresh_token)
    account.token_expires_at = datetime.now(UTC) + timedelta(seconds=tokens.expires_in)
    if tokens.scope:
        account.scopes = tokens.scope


def disconnect_account(db: Session, account: ConnectedAccount) -> bool:
    """Revoke the access at the provider and delete the stored tokens.

    Returns whether the provider confirmed the revocation; the tokens are deleted either way.
    """
    revoked = False
    # Microsoft offers no endpoint to revoke the tokens of a single application: they are
    # deleted here, and the user can remove the app at https://myapps.microsoft.com or
    # https://account.live.com/consent/Manage.
    if account.provider == Provider.GOOGLE.value:
        try:
            token = crypto.decrypt(
                account.refresh_token_encrypted or account.access_token_encrypted
            )
            revoked = google.revoke_token(token)
        except crypto.DecryptionError:
            pass

    db.delete(account)
    db.commit()
    return revoked


# --- Queries ---------------------------------------------------------------------


def list_user_accounts(db: Session, user_id: uuid.UUID) -> list[ConnectedAccount]:
    return list(
        db.scalars(
            select(ConnectedAccount)
            .where(ConnectedAccount.user_id == user_id)
            .order_by(ConnectedAccount.created_at, ConnectedAccount.id)
        )
    )


def get_user_account(
    db: Session, *, account_id: uuid.UUID, user_id: uuid.UUID
) -> ConnectedAccount | None:
    return db.scalar(
        select(ConnectedAccount).where(
            ConnectedAccount.id == account_id, ConnectedAccount.user_id == user_id
        )
    )


def list_all_accounts(
    db: Session, *, page: int = 1, page_size: int = 20
) -> tuple[list[ConnectedAccount], int]:
    total = db.scalar(select(func.count()).select_from(ConnectedAccount)) or 0
    items = db.scalars(
        select(ConnectedAccount)
        .order_by(ConnectedAccount.created_at.desc(), ConnectedAccount.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return list(items), total


# --- Access tokens ---------------------------------------------------------------


def _mark_needs_reauth(db: Session, account: ConnectedAccount) -> None:
    account.status = ConnectionStatus.NEEDS_REAUTH.value
    db.commit()


def refresh_account_token(db: Session, account: ConnectedAccount) -> str:
    """Obtain and store a new access token. Marks the account for reauthorization on failure."""
    refresh = (
        microsoft.refresh_access_token
        if account.provider == Provider.MICROSOFT.value
        else google.refresh_access_token
    )
    try:
        if account.refresh_token_encrypted is None:
            raise http.ProviderAuthError("No refresh token stored")
        tokens = refresh(crypto.decrypt(account.refresh_token_encrypted))
    except (http.ProviderAuthError, crypto.DecryptionError) as exc:
        _mark_needs_reauth(db, account)
        raise ReauthorizationRequiredError from exc

    _store_tokens(account, tokens)
    account.status = ConnectionStatus.ACTIVE.value
    db.commit()
    return tokens.access_token


def get_access_token(db: Session, account: ConnectedAccount) -> str:
    """Return a usable access token, refreshing it first if it has expired."""
    if account.status == ConnectionStatus.NEEDS_REAUTH.value:
        raise ReauthorizationRequiredError
    if as_utc(account.token_expires_at) - _EXPIRY_MARGIN <= datetime.now(UTC):
        return refresh_account_token(db, account)
    try:
        return crypto.decrypt(account.access_token_encrypted)
    except crypto.DecryptionError as exc:
        _mark_needs_reauth(db, account)
        raise ReauthorizationRequiredError from exc


def call_provider[T](db: Session, account: ConnectedAccount, call: Callable[[str], T]) -> T:
    """Run a Google or Microsoft API call with the account's access token.

    The token may have been invalidated before its expiry, so a rejected call is tried once
    more with a fresh one before the account is marked for reauthorization.
    """
    access_token = get_access_token(db, account)
    try:
        return call(access_token)
    except http.ProviderAuthError:
        access_token = refresh_account_token(db, account)
        try:
            return call(access_token)
        except http.ProviderAuthError as exc:
            _mark_needs_reauth(db, account)
            raise ReauthorizationRequiredError from exc
