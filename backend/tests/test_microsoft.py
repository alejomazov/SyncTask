"""Microsoft accounts: OAuth, Outlook calendar and Outlook mail through Microsoft Graph (RF03)."""

import contextlib
import json
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.controllers.chat import get_session_factory
from app.core import crypto
from app.integrations.anthropic import client as anthropic_client
from app.integrations.google import client as google
from app.integrations.microsoft import client as microsoft
from app.main import app
from app.models.audit_log import AuditLog
from app.models.connected_account import ConnectedAccount
from app.models.user import User
from app.modules.auth import service as auth_service
from tests.fake_anthropic import FakeAnthropic, reply
from tests.test_chat import VALID_KEY, of_type, send, set_mode, tool_results
from tests.test_google_calendar import ANA, BEA, FakeGoogle, login
from tests.test_google_calendar import connect as connect_google

GRANTED = (
    "openid email offline_access https://graph.microsoft.com/User.Read "
    "https://graph.microsoft.com/Calendars.ReadWrite https://graph.microsoft.com/Mail.Read "
    "https://graph.microsoft.com/Mail.Send"
)
OUTLOOK_ID = "AAMkAGI2THVSAAA=/x+y"


class FakeMicrosoft:
    """In-memory stand-in for Microsoft's token endpoint and the Graph endpoints SyncTask uses."""

    def __init__(self) -> None:
        self.me: dict[str, Any] = {"mail": None, "userPrincipalName": "Ana.Soto@Outlook.com"}
        self.granted_scope = GRANTED
        self.reject_code = False
        self.reject_refresh = False
        self.rotate_refresh_token = True
        self.reject_access_tokens: set[str] = set()
        self.events: list[dict] = []
        self.created_events: list[dict] = []
        self.patched_events: list[dict] = []
        self.messages: list[dict] = []
        self.unread_count = 0
        # (action, event id, body) of each answer to an invitation.
        self.responses: list[tuple[str, str, dict]] = []
        # (url, body) of each email sent or answered.
        self.sent: list[tuple[str, dict]] = []
        self.graph_status = 200
        self.requests: list[httpx.Request] = []
        self._issued = 0

    def _tokens(self) -> dict[str, Any]:
        self._issued += 1
        body: dict[str, Any] = {
            "access_token": f"ms-access-{self._issued}",
            "expires_in": 3600,
            "scope": self.granted_scope,
        }
        if self._issued == 1 or self.rotate_refresh_token:
            body["refresh_token"] = f"ms-refresh-{self._issued}"
        return body

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url).split("?")[0]

        if url == microsoft.token_endpoint():
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            assert form["client_id"] == "test-ms-client-id"
            assert form["client_secret"] == "test-ms-client-secret"
            assert "offline_access" in form["scope"]
            if form["grant_type"] == "authorization_code" and self.reject_code:
                return httpx.Response(400, json={"error": "invalid_grant"})
            if form["grant_type"] == "refresh_token" and self.reject_refresh:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json=self._tokens())

        token = request.headers["Authorization"].removeprefix("Bearer ")
        if token in self.reject_access_tokens:
            return httpx.Response(401, json={"error": {"code": "InvalidAuthenticationToken"}})
        if self.graph_status != 200:
            return httpx.Response(self.graph_status)
        if url == microsoft.ME_URL:
            return httpx.Response(200, json=self.me)
        if url == microsoft.CALENDAR_VIEW_URL:
            return httpx.Response(200, json={"value": self.events})
        if url == microsoft.EVENTS_URL and request.method == "POST":
            event = {
                **json.loads(request.content),
                "id": f"ms-created-{len(self.created_events) + 1}",
                "isOrganizer": True,
                "attendees": [],
                "webLink": "https://outlook.live.com/calendar/item/created",
            }
            self.created_events.append(event)
            return httpx.Response(201, json=event)
        if url.startswith(f"{microsoft.EVENTS_URL}/"):
            # The id is percent-encoded, so a "/" left separates the id from an action.
            encoded_id, _, action = url.removeprefix(f"{microsoft.EVENTS_URL}/").partition("/")
            event_id = unquote(encoded_id)
            if action:
                assert request.method == "POST"
                self.responses.append((action, event_id, json.loads(request.content)))
                return httpx.Response(202)
            return self._event_by_id(request, event_id)
        if url == f"{microsoft.ME_URL}/sendMail" or (
            request.method == "POST" and url.startswith(f"{microsoft.MESSAGES_URL}/")
        ):
            self.sent.append((url, json.loads(request.content)))
            return httpx.Response(202)
        if url == microsoft.INBOX_URL:
            return httpx.Response(200, json={"unreadItemCount": self.unread_count})
        if url == microsoft.INBOX_MESSAGES_URL:
            found = self.messages
            if "isRead eq false" in request.url.params.get("$filter", ""):
                found = [m for m in found if not m["isRead"]]
            return httpx.Response(200, json={"value": found[: int(request.url.params["$top"])]})
        if url.startswith(f"{microsoft.MESSAGES_URL}/"):
            message_id = unquote(url.removeprefix(f"{microsoft.MESSAGES_URL}/"))
            for message in self.messages:
                if message["id"] == message_id:
                    return httpx.Response(200, json=message)
            return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})
        raise AssertionError(f"Unexpected request to {url}")

    def _event_by_id(self, request: httpx.Request, event_id: str) -> httpx.Response:
        event = next((e for e in self.events if e["id"] == event_id), None)
        if event is None:
            return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})
        if request.method == "GET":
            return httpx.Response(200, json=event)
        changes = json.loads(request.content)
        self.patched_events.append(changes)
        event.update(changes)
        return httpx.Response(200, json=event)

    def calls_to(self, url: str) -> list[httpx.Request]:
        return [r for r in self.requests if str(r.url).split("?")[0] == url]


def outlook_event(event_id: str = "ms-1", **extra: Any) -> dict[str, Any]:
    return {
        "id": event_id,
        "subject": "Comité",
        "start": {"dateTime": "2026-10-20T19:00:00.0000000", "timeZone": "UTC"},
        "end": {"dateTime": "2026-10-20T20:00:00.0000000", "timeZone": "UTC"},
        "isAllDay": False,
        "isCancelled": False,
        "isOrganizer": True,
        "attendees": [],
        "location": {"displayName": "Sala 2"},
        "webLink": "https://outlook.live.com/calendar/item/1",
        **extra,
    }


def outlook_message(
    message_id: str = OUTLOOK_ID,
    *,
    unread: bool = True,
    received: str = "2026-10-20T15:00:00Z",
    body: str = "Hola Ana, te envío la factura.",
) -> dict[str, Any]:
    return {
        "id": message_id,
        "conversationId": "conv-1",
        "subject": "Factura de octubre",
        "from": {"emailAddress": {"name": "Proveedor", "address": "ventas@proveedor.cl"}},
        "toRecipients": [{"emailAddress": {"name": "Ana", "address": "ana.soto@outlook.com"}}],
        "bodyPreview": body[:40],
        "receivedDateTime": received,
        "isRead": not unread,
        "webLink": "https://outlook.live.com/mail/0/inbox/id/1",
        "body": {"contentType": "text", "content": body},
    }


@pytest.fixture
def fake_microsoft(monkeypatch: pytest.MonkeyPatch) -> FakeMicrosoft:
    fake = FakeMicrosoft()
    monkeypatch.setattr(microsoft, "_transport", httpx.MockTransport(fake.handler))
    return fake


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
def ana_client(client: TestClient, ana: User) -> Generator[TestClient, None, None]:
    login(client, ANA)
    yield client


@pytest.fixture
def connected(ana_client: TestClient, fake_microsoft: FakeMicrosoft) -> TestClient:
    """Ana, logged in, with an Outlook account connected."""
    connect(ana_client)
    return ana_client


@pytest.fixture
def chat(
    connected: TestClient, db: Session, fake_claude: FakeAnthropic
) -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_session_factory] = lambda: lambda: contextlib.nullcontext(db)
    response = connected.put("/settings/ai-keys/anthropic", json={"api_key": VALID_KEY})
    assert response.status_code == 200
    yield connected
    app.dependency_overrides.pop(get_session_factory, None)


def authorize(client: TestClient) -> str:
    response = client.get("/integrations/microsoft/authorize")
    assert response.status_code == 200
    return parse_qs(urlparse(response.json()["authorization_url"]).query)["state"][0]


def callback(client: TestClient, **params: str) -> str:
    response = client.get("/integrations/microsoft/callback", params=params, follow_redirects=False)
    assert response.status_code == 303
    return response.headers["location"]


def connect(client: TestClient) -> None:
    location = callback(client, code="ms-code", state=authorize(client))
    assert location.endswith("/connections?microsoft=connected")


def outlook_account(db: Session) -> ConnectedAccount:
    return db.scalars(
        select(ConnectedAccount).where(ConnectedAccount.provider == "microsoft")
    ).one()


def account_id(db: Session) -> str:
    return str(outlook_account(db).id)


# --- Connecting ------------------------------------------------------------------


def test_authorize_builds_the_consent_url(ana_client: TestClient) -> None:
    response = ana_client.get("/integrations/microsoft/authorize")

    url = urlparse(response.json()["authorization_url"])
    params = parse_qs(url.query)
    assert url.netloc == "login.microsoftonline.com"
    assert url.path == "/common/oauth2/v2.0/authorize"
    assert params["client_id"] == ["test-ms-client-id"]
    assert params["redirect_uri"] == ["http://localhost:8000/integrations/microsoft/callback"]
    assert set(params["scope"][0].split()) == {
        "openid",
        "email",
        "offline_access",
        "User.Read",
        "Calendars.ReadWrite",
        "Mail.Read",
        "Mail.Send",
    }


def test_authorize_needs_the_integration_configured(
    ana_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "microsoft_client_secret", "")

    assert ana_client.get("/integrations/microsoft/authorize").status_code == 503


def test_callback_stores_encrypted_tokens(
    ana_client: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    connect(ana_client)

    account = outlook_account(db)
    assert account.account_email == "ana.soto@outlook.com"
    assert account.scopes.split() == [
        "openid",
        "email",
        "offline_access",
        "User.Read",
        "Calendars.ReadWrite",
        "Mail.Read",
        "Mail.Send",
    ]
    assert crypto.decrypt(account.access_token_encrypted) == "ms-access-1"
    assert crypto.decrypt(account.refresh_token_encrypted or "") == "ms-refresh-1"
    [listed] = ana_client.get("/connections").json()
    assert listed["provider"] == "microsoft"
    assert listed["mail_enabled"] is True
    assert listed["calendar_write_enabled"] is True
    assert "access" not in json.dumps(listed)
    actions = list(db.scalars(select(AuditLog.action)))
    assert "connection.connected" in actions


def test_work_account_email_comes_from_mail(
    ana_client: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    fake_microsoft.me = {"mail": "Ana.Soto@Empresa.cl", "userPrincipalName": "asoto@empresa.cl"}

    connect(ana_client)

    assert outlook_account(db).account_email == "ana.soto@empresa.cl"


def test_google_state_cannot_complete_a_microsoft_authorization(
    ana_client: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    google_state = parse_qs(
        urlparse(ana_client.get("/integrations/google/authorize").json()["authorization_url"]).query
    )["state"][0]

    location = callback(ana_client, code="ms-code", state=google_state)

    assert location.endswith("/connections?microsoft=error")
    assert db.scalars(select(ConnectedAccount)).all() == []


def test_denied_consent_and_missing_calendar_permission(
    ana_client: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    location = callback(ana_client, error="access_denied", state=authorize(ana_client))
    assert location.endswith("/connections?microsoft=denied")

    fake_microsoft.granted_scope = "openid email offline_access User.Read Mail.Read"
    location = callback(ana_client, code="ms-code", state=authorize(ana_client))
    assert location.endswith("/connections?microsoft=denied")
    assert db.scalars(select(ConnectedAccount)).all() == []


def test_rejected_code_is_reported(
    ana_client: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    fake_microsoft.reject_code = True

    location = callback(ana_client, code="ms-code", state=authorize(ana_client))

    assert location.endswith("/connections?microsoft=error")
    assert db.scalars(select(ConnectedAccount)).all() == []


def test_disconnect_deletes_the_tokens(connected: TestClient, db: Session) -> None:
    account = outlook_account(db)

    assert connected.delete(f"/connections/{account.id}").status_code == 204

    assert db.scalars(select(ConnectedAccount)).all() == []
    entry = db.scalars(select(AuditLog).where(AuditLog.action == "connection.disconnected")).one()
    # Microsoft has no endpoint to revoke the tokens of one application.
    assert entry.detail["revoked_at_provider"] is False


def test_expired_token_is_refreshed_and_the_new_refresh_token_kept(
    connected: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    account = outlook_account(db)
    account.token_expires_at = datetime.now(UTC) - timedelta(minutes=5)
    db.commit()

    response = connected.get("/calendar/events")

    assert response.status_code == 200
    [graph_call] = fake_microsoft.calls_to(microsoft.CALENDAR_VIEW_URL)
    assert graph_call.headers["Authorization"] == "Bearer ms-access-2"
    assert crypto.decrypt(outlook_account(db).refresh_token_encrypted or "") == "ms-refresh-2"


def test_revoked_grant_marks_the_account_for_reauthorization(
    connected: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    fake_microsoft.reject_access_tokens = {"ms-access-1"}
    fake_microsoft.reject_refresh = True

    result = connected.get("/calendar/events").json()

    assert result["accounts"][0]["error"] == "needs_reauth"
    assert outlook_account(db).status == "needs_reauth"


# --- Calendar --------------------------------------------------------------------


def test_outlook_and_google_events_are_merged_in_order(
    connected: TestClient, fake_microsoft: FakeMicrosoft, fake_google: FakeGoogle
) -> None:
    connect_google(connected)
    fake_google.events = [
        {
            "id": "g-1",
            "summary": "Clase",
            # 17:00 UTC, before the Outlook meeting at 19:00 UTC.
            "start": {"dateTime": "2026-10-20T14:00:00-03:00"},
            "end": {"dateTime": "2026-10-20T15:00:00-03:00"},
        }
    ]
    fake_microsoft.events = [
        outlook_event(),
        outlook_event(
            "ms-2",
            subject="Feriado",
            isAllDay=True,
            start={"dateTime": "2026-10-20T00:00:00.0000000", "timeZone": "UTC"},
            end={"dateTime": "2026-10-21T00:00:00.0000000", "timeZone": "UTC"},
        ),
        outlook_event("ms-3", isCancelled=True),
        outlook_event("ms-4", attendees=[{"emailAddress": {"address": "jefe@empresa.cl"}}]),
    ]

    body = connected.get(
        "/calendar/events", params={"from": "2026-10-20T00:00:00Z", "to": "2026-10-21T00:00:00Z"}
    ).json()

    assert [(e["id"], e["provider"]) for e in body["events"]] == [
        ("ms-2", "microsoft"),
        ("g-1", "google"),
        ("ms-1", "microsoft"),
        ("ms-4", "microsoft"),
    ]
    holiday, _, meeting, shared = body["events"]
    assert holiday == {
        **holiday,
        "all_day": True,
        "start": "2026-10-20",
        "end": "2026-10-21",
    }
    assert meeting["start"] == "2026-10-20T19:00:00+00:00"
    assert meeting["location"] == "Sala 2"
    assert meeting["editable"] is True
    assert (meeting["guest_count"], meeting["my_response"]) == (0, None)
    # Organized by the user, with a guest: it can be edited, and the guest is told.
    assert shared["editable"] is True
    assert shared["guest_count"] == 1
    [view] = fake_microsoft.calls_to(microsoft.CALENDAR_VIEW_URL)
    assert view.headers["Prefer"] == 'outlook.timezone="UTC"'
    assert view.url.params["startDateTime"] == "2026-10-20T00:00:00+00:00"
    assert {a["provider"] for a in body["accounts"]} == {"google", "microsoft"}


def test_timed_event_is_created_in_outlook(
    connected: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    response = connected.post(
        "/calendar/events",
        json={
            "title": "Reunión de tesis",
            "all_day": False,
            "start": "2026-10-20T15:00:00-03:00",
            "end": "2026-10-20T16:00:00-03:00",
            "location": "Sala 3",
            "description": "Capítulo IV",
        },
    )

    assert response.status_code == 201
    assert response.json()["start"] == "2026-10-20T18:00:00+00:00"
    [sent] = fake_microsoft.created_events
    assert {k: v for k, v in sent.items() if k not in ("id", "isOrganizer", "webLink")} == {
        "subject": "Reunión de tesis",
        "isAllDay": False,
        "start": {"dateTime": "2026-10-20T18:00:00", "timeZone": "UTC"},
        "end": {"dateTime": "2026-10-20T19:00:00", "timeZone": "UTC"},
        "location": {"displayName": "Sala 3"},
        "body": {"contentType": "text", "content": "Capítulo IV"},
        "attendees": [],
    }


def test_all_day_event_ends_at_midnight_after_the_last_day(
    connected: TestClient, fake_microsoft: FakeMicrosoft
) -> None:
    response = connected.post(
        "/calendar/events",
        json={
            "title": "Congreso",
            "all_day": True,
            "start_date": "2026-11-03",
            "end_date": "2026-11-05",
        },
    )

    assert response.status_code == 201
    [sent] = fake_microsoft.created_events
    assert sent["isAllDay"] is True
    assert sent["start"] == {"dateTime": "2026-11-03T00:00:00", "timeZone": "UTC"}
    assert sent["end"] == {"dateTime": "2026-11-06T00:00:00", "timeZone": "UTC"}


def test_outlook_event_is_edited(
    connected: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    fake_microsoft.events = [outlook_event()]

    response = connected.patch(
        f"/calendar/events/{account_id(db)}/ms-1",
        json={
            "title": "Comité de tesis",
            "location": "",
            "all_day": False,
            "start": "2026-10-20T18:00:00-03:00",
            "end": "2026-10-20T19:00:00-03:00",
        },
    )

    assert response.status_code == 200
    assert fake_microsoft.patched_events == [
        {
            "subject": "Comité de tesis",
            "location": {"displayName": ""},
            "isAllDay": False,
            "start": {"dateTime": "2026-10-20T21:00:00", "timeZone": "UTC"},
            "end": {"dateTime": "2026-10-20T22:00:00", "timeZone": "UTC"},
        }
    ]
    assert response.json()["location"] is None


def test_shared_outlook_meeting_is_not_edited(
    connected: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    fake_microsoft.events = [outlook_event(isOrganizer=False)]

    response = connected.patch(f"/calendar/events/{account_id(db)}/ms-1", json={"title": "X"})

    assert response.status_code == 409
    assert fake_microsoft.patched_events == []


def test_outlook_outage_is_reported_without_breaking_the_account(
    connected: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    fake_microsoft.graph_status = 503

    result = connected.get("/calendar/events").json()

    assert result["accounts"][0]["error"] == "provider_unavailable"
    assert outlook_account(db).status == "active"


# --- Mail ------------------------------------------------------------------------


def test_inbox_is_read_from_outlook(connected: TestClient, fake_microsoft: FakeMicrosoft) -> None:
    fake_microsoft.messages = [outlook_message()]

    body = connected.get("/mail/messages").json()

    [message] = body["messages"]
    assert message["provider"] == "microsoft"
    assert message["sender_name"] == "Proveedor"
    assert message["sender_email"] == "ventas@proveedor.cl"
    assert message["subject"] == "Factura de octubre"
    assert message["unread"] is True
    assert message["html_link"] == "https://outlook.live.com/mail/0/inbox/id/1"
    [listing] = fake_microsoft.calls_to(microsoft.INBOX_MESSAGES_URL)
    assert listing.url.params["$orderby"] == "receivedDateTime desc"


def test_unread_filter_and_search(connected: TestClient, fake_microsoft: FakeMicrosoft) -> None:
    fake_microsoft.messages = [outlook_message("m1"), outlook_message("m2", unread=False)]

    unread = connected.get("/mail/messages", params={"unread": "true"}).json()["messages"]
    assert [m["id"] for m in unread] == ["m1"]
    first = fake_microsoft.calls_to(microsoft.INBOX_MESSAGES_URL)[-1]
    assert first.url.params["$filter"].endswith("isRead eq false")

    found = microsoft.list_messages("ms-access-1", max_results=10, query='factura "oct"')
    assert [m.id for m in found] == ["m1", "m2"]
    search = fake_microsoft.calls_to(microsoft.INBOX_MESSAGES_URL)[-1]
    assert search.url.params["$search"] == '"factura oct"'
    assert "$orderby" not in search.url.params


def test_read_one_outlook_message(
    connected: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    fake_microsoft.messages = [outlook_message()]

    response = connected.get(f"/mail/messages/{account_id(db)}/{OUTLOOK_ID.replace('/', '%2F')}")

    assert response.status_code == 200
    assert response.json()["body"] == "Hola Ana, te envío la factura."
    [read] = [
        r for r in fake_microsoft.requests if str(r.url).startswith(f"{microsoft.MESSAGES_URL}/")
    ]
    assert read.headers["Prefer"] == 'outlook.body-content-type="text"'


def test_unread_summary_uses_the_inbox_counter(
    connected: TestClient, fake_microsoft: FakeMicrosoft
) -> None:
    fake_microsoft.unread_count = 40
    fake_microsoft.messages = [outlook_message()]

    summary = connected.get("/mail/unread", params={"limit": 25}).json()

    assert summary["count"] == 25
    assert summary["latest"]["subject"] == "Factura de octubre"


def test_mail_is_isolated_between_users(
    client: TestClient, connected: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    fake_microsoft.messages = [outlook_message()]
    ana_account = account_id(db)
    auth_service.register_user(db, **BEA)
    login(client, BEA)

    assert client.get("/mail/messages").json()["messages"] == []
    assert client.get(f"/mail/messages/{ana_account}/m1").status_code == 404


# --- Assistant -------------------------------------------------------------------


def test_assistant_lists_outlook_emails(
    chat: TestClient, fake_claude: FakeAnthropic, fake_microsoft: FakeMicrosoft
) -> None:
    fake_microsoft.messages = [outlook_message()]
    fake_claude.script = [
        reply("", [("list_emails", {"query": None, "unread_only": False})]),
        reply("Tienes una factura."),
    ]

    send(chat, "¿Qué correos tengo?")

    result = json.loads(tool_results(fake_claude.requests[1])[0]["content"])
    [email] = result["emails"]
    assert email["account"] == "ana.soto@outlook.com"
    assert email["from"] == "Proveedor <ventas@proveedor.cl>"


def test_assistant_creates_an_event_in_outlook(
    chat: TestClient, fake_claude: FakeAnthropic, fake_microsoft: FakeMicrosoft
) -> None:
    set_mode(chat, "automatic")
    call = {
        "title": "Reunión",
        "description": None,
        "location": None,
        "all_day": False,
        "start": "2026-10-20T15:00:00-03:00",
        "end": "2026-10-20T16:00:00-03:00",
        "start_date": None,
        "end_date": None,
        "account": "ana.soto@outlook.com",
    }
    fake_claude.script = [reply("", [("create_calendar_event", call)]), reply("Listo.")]

    events = send(chat, "Agenda una reunión mañana a las 15")

    [event] = of_type(events, "action")
    assert event["action"]["status"] == "executed"
    assert "calendario de ana.soto@outlook.com" in event["action"]["summary"]
    assert len(fake_microsoft.created_events) == 1


# --- Invitations and sending -----------------------------------------------------


def test_outlook_invitation_is_accepted(
    connected: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    fake_microsoft.events = [
        outlook_event(
            "AAMkAG=/inv+1",
            isOrganizer=False,
            organizer={"emailAddress": {"address": "Jefe@Empresa.cl"}},
            responseStatus={"response": "notResponded"},
            attendees=[{"emailAddress": {"address": "ana.soto@outlook.com"}}],
        )
    ]
    listed = connected.get(
        "/calendar/events", params={"from": "2026-10-20T00:00:00Z", "to": "2026-10-21T00:00:00Z"}
    ).json()["events"]
    [event] = listed
    assert (event["editable"], event["my_response"]) == (False, "needs_action")
    assert event["organizer_email"] == "jefe@empresa.cl"

    response = connected.post(
        f"/calendar/events/{account_id(db)}/AAMkAG=/inv+1/response",
        json={"response": "tentative", "comment": "Llego tarde"},
    )

    assert response.status_code == 200
    assert response.json()["my_response"] == "tentative"
    assert fake_microsoft.responses == [
        ("tentativelyAccept", "AAMkAG=/inv+1", {"comment": "Llego tarde", "sendResponse": True})
    ]


def test_outlook_meeting_with_guests_is_edited(
    connected: TestClient, fake_microsoft: FakeMicrosoft, db: Session
) -> None:
    fake_microsoft.events = [
        outlook_event(attendees=[{"emailAddress": {"address": "jefe@empresa.cl"}}])
    ]

    response = connected.patch(f"/calendar/events/{account_id(db)}/ms-1", json={"title": "X"})

    assert response.status_code == 200
    assert fake_microsoft.patched_events == [{"subject": "X"}]


def test_email_is_sent_from_outlook(
    connected: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    response = connected.post(
        "/mail/messages",
        json={"to": ["juan@example.com"], "subject": "Hola", "body": "Te escribo."},
    )

    assert response.status_code == 201
    [(url, body)] = fake_microsoft.sent
    assert url == f"{microsoft.ME_URL}/sendMail"
    assert body == {
        "message": {
            "subject": "Hola",
            "body": {"contentType": "Text", "content": "Te escribo."},
            "toRecipients": [{"emailAddress": {"address": "juan@example.com"}}],
            "ccRecipients": [],
        },
        "saveToSentItems": True,
    }


def test_outlook_email_is_answered_to_everyone(
    connected: TestClient, db: Session, fake_microsoft: FakeMicrosoft
) -> None:
    fake_microsoft.messages = [
        {
            **outlook_message(),
            "ccRecipients": [{"emailAddress": {"address": "jefa@proveedor.cl"}}],
        }
    ]

    response = connected.post(
        f"/mail/messages/{account_id(db)}/{OUTLOOK_ID}/reply",
        json={"body": "Gracias <3\nAna", "reply_all": True},
    )

    assert response.status_code == 201
    assert response.json()["to"] == ["ventas@proveedor.cl"]
    assert response.json()["cc"] == ["jefa@proveedor.cl"]
    assert response.json()["subject"] == "Re: Factura de octubre"
    [(url, body)] = fake_microsoft.sent
    assert url == f"{microsoft.MESSAGES_URL}/{quote(OUTLOOK_ID, safe='')}/replyAll"
    assert body == {"comment": "Gracias &lt;3<br>Ana"}
