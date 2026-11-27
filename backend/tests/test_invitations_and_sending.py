"""Answering invitations and sending or answering emails, from the API and the assistant."""

import base64
import contextlib
import email
import email.policy
import json
from collections.abc import Generator
from email.message import Message
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.controllers.chat import get_session_factory
from app.integrations.anthropic import client as anthropic_client
from app.integrations.google import client as google
from app.main import app
from app.models.audit_log import AuditLog
from app.models.connected_account import ConnectedAccount
from app.models.user import User
from app.modules.audit import service as audit
from app.modules.audit.actions import AuditAction
from app.modules.auth import service as auth_service
from app.services import mail
from tests.fake_anthropic import FakeAnthropic, reply
from tests.test_calendar_create import account_id
from tests.test_chat import VALID_KEY, of_type, pending_action, send, set_mode, tool_results
from tests.test_gmail import message
from tests.test_google_calendar import ANA, FakeGoogle, connect, login

ANA_EMAIL = "ana.personal@gmail.com"
INVITATION_ID = "inv123"


@pytest.fixture
def fake_google(monkeypatch: pytest.MonkeyPatch) -> FakeGoogle:
    fake = FakeGoogle()
    monkeypatch.setattr(google, "_transport", httpx.MockTransport(fake.handler))
    return fake


@pytest.fixture
def fake_claude(monkeypatch: pytest.MonkeyPatch) -> FakeAnthropic:
    fake = FakeAnthropic()
    monkeypatch.setattr(anthropic_client, "_client_factory", fake.for_key)
    return fake


@pytest.fixture
def ana(db: Session) -> User:
    return auth_service.register_user(db, **ANA)


@pytest.fixture
def ana_client(
    client: TestClient, ana: User, fake_google: FakeGoogle
) -> Generator[TestClient, None, None]:
    """Client logged in as Ana, with a Google account connected."""
    login(client, ANA)
    connect(client)
    yield client


@pytest.fixture
def chat(
    ana_client: TestClient, db: Session, fake_claude: FakeAnthropic
) -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_session_factory] = lambda: lambda: contextlib.nullcontext(db)
    response = ana_client.put("/settings/ai-keys/anthropic", json={"api_key": VALID_KEY})
    assert response.status_code == 200
    yield ana_client
    app.dependency_overrides.pop(get_session_factory, None)


def invitation(**extra: Any) -> dict[str, Any]:
    return {
        "id": INVITATION_ID,
        "status": "confirmed",
        "summary": "Comité de carrera",
        "start": {"dateTime": "2026-10-21T10:00:00-03:00"},
        "end": {"dateTime": "2026-10-21T11:00:00-03:00"},
        "organizer": {"email": "jefe@empresa.cl"},
        "attendees": [
            {"email": "jefe@empresa.cl", "organizer": True, "responseStatus": "accepted"},
            {"email": ANA_EMAIL, "self": True, "responseStatus": "needsAction"},
        ],
        **extra,
    }


def audits(db: Session, action: AuditAction) -> list[AuditLog]:
    return list(db.scalars(select(AuditLog).where(AuditLog.action == action.value)))


def sent_email(payload: dict[str, Any]) -> Message:
    raw = base64.urlsafe_b64decode(payload["raw"])
    return email.message_from_bytes(raw, policy=email.policy.default)


def gmail_message(**extra: Any) -> dict[str, Any]:
    """An email to Ana and Luis, copied to Marta, with the headers needed to answer it."""
    raw = message("m1", subject="Reunión del lunes")
    raw["payload"]["headers"] = [
        {"name": "From", "value": "Juan Pérez <juan@example.com>"},
        {"name": "To", "value": f"Ana <{ANA_EMAIL}>, luis@example.com"},
        {"name": "Cc", "value": "marta@example.com"},
        {"name": "Subject", "value": "Reunión del lunes"},
        {"name": "Message-ID", "value": "<abc@mail.example.com>"},
        {"name": "References", "value": "<prev@mail.example.com>"},
        *extra.get("headers", []),
    ]
    return raw


# --- Invitations -----------------------------------------------------------------


def test_invitations_are_listed_with_the_answer(
    ana_client: TestClient, fake_google: FakeGoogle
) -> None:
    fake_google.events = [invitation()]

    [event] = ana_client.get(
        "/calendar/events", params={"from": "2026-10-20T00:00:00Z", "to": "2026-10-23T00:00:00Z"}
    ).json()["events"]

    assert event["editable"] is False
    assert event["is_organizer"] is False
    assert event["organizer_email"] == "jefe@empresa.cl"
    assert event["my_response"] == "needs_action"
    assert event["guest_count"] == 1


def test_invitation_is_accepted_and_the_organizer_told(
    ana_client: TestClient, db: Session, fake_google: FakeGoogle
) -> None:
    fake_google.events = [invitation()]

    response = ana_client.post(
        f"/calendar/events/{account_id(ana_client)}/{INVITATION_ID}/response",
        json={"response": "accepted", "comment": "Ahí estaré"},
    )

    assert response.status_code == 200
    assert response.json()["my_response"] == "accepted"
    [changes] = fake_google.patched_events
    # Every guest is sent back, only Ana's answer changes.
    assert changes["attendees"] == [
        {"email": "jefe@empresa.cl", "organizer": True, "responseStatus": "accepted"},
        {"email": ANA_EMAIL, "self": True, "responseStatus": "accepted", "comment": "Ahí estaré"},
    ]
    [patch] = [r for r in fake_google.requests if r.method == "PATCH"]
    assert patch.url.params["sendUpdates"] == "all"
    [entry] = audits(db, AuditAction.CALENDAR_INVITATION_RESPONDED)
    assert entry.detail["response"] == "accepted"


def test_own_event_cannot_be_answered(ana_client: TestClient, fake_google: FakeGoogle) -> None:
    fake_google.events = [invitation(organizer={"email": ANA_EMAIL, "self": True})]

    response = ana_client.post(
        f"/calendar/events/{account_id(ana_client)}/{INVITATION_ID}/response",
        json={"response": "declined"},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "not_invited"
    assert fake_google.patched_events == []


def test_invalid_answer_is_rejected(ana_client: TestClient, fake_google: FakeGoogle) -> None:
    fake_google.events = [invitation()]

    response = ana_client.post(
        f"/calendar/events/{account_id(ana_client)}/{INVITATION_ID}/response",
        json={"response": "maybe"},
    )

    assert response.status_code == 422


def test_assistant_declines_an_invitation_right_away_in_automatic_mode(
    chat: TestClient, fake_claude: FakeAnthropic, fake_google: FakeGoogle
) -> None:
    set_mode(chat, "automatic")
    fake_google.events = [invitation()]
    answer = {
        "account": ANA_EMAIL,
        "event_id": INVITATION_ID,
        "response": "declined",
        "comment": None,
    }
    fake_claude.script = [
        reply("", [("respond_to_event_invitation", answer)]),
        reply("Listo."),
    ]

    events = send(chat, "Rechaza el comité", timezone="America/Santiago")

    [event] = of_type(events, "action")
    assert event["action"]["status"] == "executed"
    assert event["action"]["summary"] == (
        "Rechazar la invitación a «Comité de carrera» el 21-10-2026 de 10:00 a 11:00, de "
        "jefe@empresa.cl (calendario de ana.personal@gmail.com)"
    )
    assert fake_google.patched_events[0]["attendees"][1]["responseStatus"] == "declined"


def test_editing_a_meeting_with_guests_always_waits_for_confirmation(
    chat: TestClient, fake_claude: FakeAnthropic, fake_google: FakeGoogle
) -> None:
    set_mode(chat, "automatic")
    fake_google.events = [
        invitation(
            organizer={"email": ANA_EMAIL, "self": True},
            attendees=[{"email": "juan@example.com"}, {"email": "luis@example.com"}],
        )
    ]
    change = {"account": ANA_EMAIL, "event_id": INVITATION_ID, "title": "Comité"}
    fake_claude.script = [reply("", [("update_calendar_event", change)]), reply("Confírmalo.")]

    events = send(chat, "Renombra el comité")

    [event] = of_type(events, "action")
    assert event["action"]["status"] == "pending"
    assert event["action"]["summary"].endswith("; se notificará a 2 invitados)")
    assert fake_google.patched_events == []


# --- Sending ---------------------------------------------------------------------


def test_email_is_sent_from_gmail(
    ana_client: TestClient, db: Session, fake_google: FakeGoogle
) -> None:
    response = ana_client.post(
        "/mail/messages",
        json={
            "to": ["juan@example.com"],
            "cc": ["marta@example.com", "JUAN@example.com"],
            "subject": "Informe",
            "body": "Hola Juan,\nte envío el informe.",
        },
    )

    assert response.status_code == 201
    assert response.json() == {
        "account_id": account_id(ana_client),
        "account_email": ANA_EMAIL,
        "to": ["juan@example.com"],
        # A recipient already in "to" is not copied again.
        "cc": ["marta@example.com"],
        "subject": "Informe",
    }
    [payload] = fake_google.sent
    assert "threadId" not in payload
    sent = sent_email(payload)
    assert sent["From"] == ANA_EMAIL
    assert sent["To"] == "juan@example.com"
    assert sent["Cc"] == "marta@example.com"
    assert sent["Subject"] == "Informe"
    assert sent.get_payload(decode=True).decode().strip() == "Hola Juan,\nte envío el informe."
    [entry] = audits(db, AuditAction.MAIL_SENT)
    # The text of the email is not kept.
    assert entry.detail == {
        "account": ANA_EMAIL,
        "to": ["juan@example.com"],
        "cc": ["marta@example.com"],
        "subject": "Informe",
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"to": [], "subject": "X", "body": "Y"},
        {"to": ["no-es-un-correo"], "subject": "X", "body": "Y"},
        {"to": ["juan@example.com"], "subject": "", "body": "Y"},
        {"to": [f"p{i}@example.com" for i in range(11)], "subject": "X", "body": "Y"},
        {"to": ["juan@example.com"], "subject": "X", "body": "Y", "attachments": []},
    ],
)
def test_invalid_emails_are_rejected(
    ana_client: TestClient, fake_google: FakeGoogle, payload: dict[str, Any]
) -> None:
    assert ana_client.post("/mail/messages", json=payload).status_code == 422
    assert fake_google.sent == []


def test_account_without_the_send_permission_cannot_send(
    ana_client: TestClient, db: Session, fake_google: FakeGoogle
) -> None:
    account = db.scalars(select(ConnectedAccount)).one()
    account.scopes = account.scopes.replace(google.GMAIL_SEND_SCOPE, "")
    db.commit()

    response = ana_client.post(
        "/mail/messages", json={"to": ["juan@example.com"], "subject": "X", "body": "Y"}
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "missing_permission"
    assert ana_client.get("/connections").json()[0]["mail_send_enabled"] is False
    assert fake_google.sent == []


def test_sending_stops_at_the_hourly_limit(
    ana_client: TestClient, db: Session, ana: User, fake_google: FakeGoogle
) -> None:
    for _ in range(mail.MAX_SENT_PER_HOUR):
        audit.record(db, AuditAction.MAIL_SENT, actor_id=ana.id, detail={})

    response = ana_client.post(
        "/mail/messages", json={"to": ["juan@example.com"], "subject": "X", "body": "Y"}
    )

    assert response.status_code == 429
    assert response.json()["detail"] == "send_limit_reached"
    assert fake_google.sent == []


def test_email_is_answered_in_its_thread(
    ana_client: TestClient, db: Session, fake_google: FakeGoogle
) -> None:
    fake_google.messages = [gmail_message()]

    response = ana_client.post(
        f"/mail/messages/{account_id(ana_client)}/m1/reply", json={"body": "Confirmo."}
    )

    assert response.status_code == 201
    assert response.json()["to"] == ["juan@example.com"]
    assert response.json()["cc"] == []
    [payload] = fake_google.sent
    assert payload["threadId"] == "thread-m1"
    sent = sent_email(payload)
    assert sent["Subject"] == "Re: Reunión del lunes"
    assert sent["In-Reply-To"] == "<abc@mail.example.com>"
    assert sent["References"] == "<prev@mail.example.com> <abc@mail.example.com>"
    assert len(audits(db, AuditAction.MAIL_REPLIED)) == 1


def test_answer_to_everyone_leaves_the_user_out(
    ana_client: TestClient, fake_google: FakeGoogle
) -> None:
    fake_google.messages = [
        gmail_message(headers=[{"name": "Reply-To", "value": "equipo@example.com"}])
    ]

    response = ana_client.post(
        f"/mail/messages/{account_id(ana_client)}/m1/reply",
        json={"body": "Confirmo.", "reply_all": True},
    )

    assert response.status_code == 201
    assert response.json()["to"] == ["equipo@example.com"]
    assert response.json()["cc"] == ["luis@example.com", "marta@example.com"]


def test_answering_a_missing_email(ana_client: TestClient, fake_google: FakeGoogle) -> None:
    response = ana_client.post(
        f"/mail/messages/{account_id(ana_client)}/nope/reply", json={"body": "Hola"}
    )

    assert response.status_code == 404
    assert fake_google.sent == []


# --- Assistant -------------------------------------------------------------------


NEW_EMAIL = {
    "account": None,
    "to": ["juan@example.com"],
    "cc": [],
    "subject": "Informe",
    "body": "Hola Juan, te envío el informe.",
}


def test_sending_always_waits_for_confirmation(
    chat: TestClient, db: Session, fake_claude: FakeAnthropic, fake_google: FakeGoogle
) -> None:
    set_mode(chat, "automatic")
    fake_claude.script = [reply("", [("send_email", NEW_EMAIL)]), reply("Confírmalo.")]

    events = send(chat, "Escríbele a juan@example.com que le envío el informe")

    [event] = of_type(events, "action")
    assert event["action"]["status"] == "pending"
    # The account left open is fixed before the user confirms.
    assert event["action"]["input"]["account"] == ANA_EMAIL
    assert event["action"]["summary"] == (
        "Enviar un correo desde ana.personal@gmail.com a juan@example.com\n\n"
        "Asunto: «Informe»\n\nHola Juan, te envío el informe."
    )
    assert fake_google.sent == []

    interaction_id, action_id = pending_action(events)
    response = chat.post(f"/chat/interactions/{interaction_id}/actions/{action_id}/confirm")

    assert response.json()["actions"][0]["status"] == "executed"
    assert sent_email(fake_google.sent[0])["To"] == "juan@example.com"
    [entry] = audits(db, AuditAction.MAIL_SENT)
    assert entry.detail["via"] == "assistant"


def test_recipients_the_user_never_gave_are_pointed_out(
    chat: TestClient, fake_claude: FakeAnthropic, fake_google: FakeGoogle
) -> None:
    other = {**NEW_EMAIL, "cc": ["extrano@otro.com"]}
    fake_claude.script = [reply("", [("send_email", other)]), reply("Confírmalo.")]

    events = send(chat, "Escríbele a juan@example.com")

    [event] = of_type(events, "action")
    assert "⚠️ Revisa los destinatarios: extrano@otro.com" in event["action"]["summary"]


def test_assistant_answers_an_email(
    chat: TestClient, fake_claude: FakeAnthropic, fake_google: FakeGoogle
) -> None:
    fake_google.messages = [gmail_message()]
    answer = {
        "account_id": account_id(chat),
        "message_id": "m1",
        "body": "Confirmo la reunión.",
        "reply_all": False,
    }
    fake_claude.script = [reply("", [("reply_to_email", answer)]), reply("Confírmalo.")]

    events = send(chat, "Contéstale a Juan que confirmo")

    [event] = of_type(events, "action")
    assert event["action"]["summary"] == (
        "Responder el correo «Reunión del lunes» de juan@example.com, desde "
        "ana.personal@gmail.com a juan@example.com\n\n"
        "Asunto: «Re: Reunión del lunes»\n\nConfirmo la reunión."
    )
    interaction_id, action_id = pending_action(events)
    chat.post(f"/chat/interactions/{interaction_id}/actions/{action_id}/confirm")
    assert fake_google.sent[0]["threadId"] == "thread-m1"


def test_assistant_is_told_when_mail_cannot_be_sent(
    chat: TestClient, db: Session, fake_claude: FakeAnthropic, fake_google: FakeGoogle
) -> None:
    account = db.scalars(select(ConnectedAccount)).one()
    account.scopes = account.scopes.replace(google.GMAIL_SEND_SCOPE, "")
    db.commit()
    fake_claude.script = [reply("", [("send_email", NEW_EMAIL)]), reply("Falta el permiso.")]

    events = send(chat, "Escríbele a juan@example.com")

    assert of_type(events, "action") == []
    result = json.loads(tool_results(fake_claude.requests[1])[0]["content"])
    assert result["error"] == "missing_permission"
    assert result["accounts"][0]["can_send_email"] is False
