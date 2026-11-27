import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints, model_validator

# Gmail ids are short hexadecimal strings; Outlook ids are long and base64-like.
MESSAGE_ID_PATTERN = r"^[A-Za-z0-9_=+/-]{1,512}$"

MAX_RECIPIENTS = 10
MailSubject = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
MailBody = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20_000)]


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
    # Whether mail can be sent from this account.
    send_enabled: bool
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


class NewMailFields(BaseModel):
    """A new plain-text email. Attachments are not supported."""

    to: Annotated[list[EmailStr], Field(min_length=1)]
    cc: list[EmailStr] = []
    subject: MailSubject
    body: MailBody

    @model_validator(mode="after")
    def _check_recipients(self) -> "NewMailFields":
        if len(self.to) + len(self.cc) > MAX_RECIPIENTS:
            raise ValueError(f"an email can have at most {MAX_RECIPIENTS} recipients")
        return self


class MailSend(NewMailFields):
    model_config = ConfigDict(extra="forbid")

    # May be omitted when a single connected account can send mail.
    account_id: uuid.UUID | None = None


class MailReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: MailBody
    # True to answer everyone in the conversation, not only the sender.
    reply_all: bool = False


class MailSentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    account_id: uuid.UUID
    account_email: str
    to: list[str]
    cc: list[str]
    subject: str
