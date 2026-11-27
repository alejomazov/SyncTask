import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict

# Gmail ids are short hexadecimal strings; Outlook ids are long and base64-like.
MESSAGE_ID_PATTERN = r"^[A-Za-z0-9_=+/-]{1,512}$"


class MailMessageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    account_id: uuid.UUID
    account_email: str
    provider: str
    sender_name: str
    sender_email: str
    subject: str
    snippet: str
    received_at: datetime
    unread: bool
    html_link: str


class MailMessageDetail(MailMessageRead):
    recipients: str
    body: str
    # True when the text was cut because the message is very long.
    body_truncated: bool


class MailAccountResult(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    account_id: uuid.UUID
    account_email: str
    provider: str
    status: str
    error: str | None


class MailUnreadSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    # Capped at the requested limit.
    count: int
    latest: MailMessageRead | None
    accounts: list[MailAccountResult]


class MailMessagesResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    messages: list[MailMessageRead]
    accounts: list[MailAccountResult]
