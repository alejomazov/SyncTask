"""Editing calendar events from the API and the assistant (RF11)."""

import contextlib
import json
from collections.abc import Generator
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
from app.modules.auth import service as auth_service
from tests.fake_anthropic import FakeAnthropic, reply
from tests.test_calendar_create import READ_ONLY_SCOPE, account_id
from tests.test_chat import VALID_KEY, of_type, pending_action, send, set_mode, tool_results
from tests.test_google_calendar import ANA, FakeGoogle, connect, login

EVENT_ID = "evt123"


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


def thesis_meeting(**extra: Any) -> dict[str, Any]:
    return {
        "id": EVENT_ID,
        "status": "confirmed",
        "summary": "Reunión de tesis",
        "start": {"dateTime": "2026-10-20T15:00:00-03:00"},
        "end": {"dateTime": "2026-10-20T16:00:00-03:00"},
        "organizer": {"email": "ana.personal@gmail.com", "self": True},
        **extra,
    }


@pytest.fixture
def meeting(fake_google: FakeGoogle) -> dict[str, Any]:
    event = thesis_meeting()
    fake_google.events = [event]
    return event


def url(client: TestClient, event_id: str = EVENT_ID) -> str:
    return f"/calendar/events/{account_id(client)}/{event_id}"


def update_audits(db: Session) -> list[AuditLog]:
    return list(db.scalars(select(AuditLog).where(AuditLog.action == "calendar.event_updated")))


def call(**changes: Any) -> dict[str, Any]:
    """Input of update_calendar_event: the tool is not strict, so only changed fields are sent."""
    return {"account": "ana.personal@gmail.com", "event_id": EVENT_ID, **changes}


# --- Endpoint --------------------------------------------------------------------


def test_editing_an_event_requires_session(client: TestClient) -> None:
    response = client.patch(
        f"/calendar/events/00000000-0000-0000-0000-000000000000/{EVENT_ID}", json={"title": "X"}
    )
    assert response.status_code == 401


def test_title_and_place_change_without_touching_the_timing(
    ana_client: TestClient, db: Session, fake_google: FakeGoogle, meeting: dict[str, Any]
) -> None:
    response = ana_client.patch(url(ana_client), json={"title": "Tesis", "location": "Sala 4"})

    assert response.status_code == 200
    body = response.json()
    assert body["title"] == "Tesis"
    assert body["location"] == "Sala 4"
    assert body["start"] == "2026-10-20T15:00:00-03:00"
    assert body["editable"] is True
    assert fake_google.patched_events == [{"summary": "Tesis", "location": "Sala 4"}]
    [patch] = [r for r in fake_google.requests if r.method == "PATCH"]
    # Nobody is notified by email of the change.
    assert patch.url.params["sendUpdates"] == "none"
    [entry] = update_audits(db)
    assert entry.detail == {
        "title": "Tesis",
        "account": "ana.personal@gmail.com",
        "event_id": EVENT_ID,
    }


def test_timed_event_can_become_an_all_day_one(
    ana_client: TestClient, fake_google: FakeGoogle, meeting: dict[str, Any]
) -> None:
    response = ana_client.patch(url(ana_client), json={"all_day": True, "start_date": "2026-10-21"})

    assert response.status_code == 200
    assert response.json()["all_day"] is True
    assert fake_google.patched_events == [
        {
            "start": {"date": "2026-10-21", "dateTime": None},
            "end": {"date": "2026-10-22", "dateTime": None},
        }
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"start": "2026-10-20T17:00:00-03:00", "end": "2026-10-20T18:00:00-03:00"},
        {"all_day": False, "start": "2026-10-20T17:00:00-03:00"},
        {"title": ""},
        {"attendees": [{"email": "juan@example.com"}]},
    ],
)
def test_invalid_changes_are_rejected(
    ana_client: TestClient, fake_google: FakeGoogle, meeting: dict[str, Any], payload: dict
) -> None:
    assert ana_client.patch(url(ana_client), json=payload).status_code == 422
    assert fake_google.patched_events == []


def test_missing_event_is_reported(ana_client: TestClient, meeting: dict[str, Any]) -> None:
    response = ana_client.patch(url(ana_client, "otro"), json={"title": "X"})

    assert response.status_code == 404
    assert response.json()["detail"] == "event_not_found"


def test_meeting_with_guests_is_edited_and_the_guests_told(
    ana_client: TestClient, db: Session, fake_google: FakeGoogle
) -> None:
    fake_google.events = [thesis_meeting(attendees=[{"email": "juan@example.com"}])]

    response = ana_client.patch(url(ana_client), json={"title": "Tesis"})

    assert response.status_code == 200
    assert response.json()["guest_count"] == 1
    [patch] = [r for r in fake_google.requests if r.method == "PATCH"]
    assert patch.url.params["sendUpdates"] == "all"
    assert len(update_audits(db)) == 1


def test_meetings_organized_by_someone_else_are_not_edited(
    ana_client: TestClient, db: Session, fake_google: FakeGoogle
) -> None:
    fake_google.events = [
        thesis_meeting(
            organizer={"email": "jefe@empresa.cl"},
            attendees=[{"email": "ana.personal@gmail.com", "self": True}],
        )
    ]

    response = ana_client.patch(url(ana_client), json={"title": "X"})

    assert response.status_code == 409
    assert response.json()["detail"] == "event_not_editable"
    assert fake_google.patched_events == []
    assert update_audits(db) == []


def test_account_without_the_permission_cannot_edit(
    ana_client: TestClient, db: Session, fake_google: FakeGoogle, meeting: dict[str, Any]
) -> None:
    account = db.scalars(select(ConnectedAccount)).one()
    account.scopes = READ_ONLY_SCOPE
    db.commit()

    response = ana_client.patch(url(ana_client), json={"title": "X"})

    assert response.status_code == 409
    assert response.json()["detail"] == "missing_permission"


def test_google_failure_is_reported(
    ana_client: TestClient, db: Session, fake_google: FakeGoogle, meeting: dict[str, Any]
) -> None:
    fake_google.patch_status = 500

    response = ana_client.patch(url(ana_client), json={"title": "X"})

    assert response.status_code == 502
    assert update_audits(db) == []


def test_listed_events_say_whether_they_can_be_edited(
    ana_client: TestClient, fake_google: FakeGoogle
) -> None:
    fake_google.events = [
        thesis_meeting(),
        thesis_meeting(id="shared", organizer={"email": "jefe@empresa.cl"}),
    ]

    events = ana_client.get(
        "/calendar/events", params={"from": "2026-10-19T00:00:00Z", "to": "2026-10-22T00:00:00Z"}
    ).json()["events"]

    assert [(e["id"], e["editable"]) for e in events] == [(EVENT_ID, True), ("shared", False)]


# --- Assistant -------------------------------------------------------------------


def test_calendar_listing_gives_the_ids_needed_to_edit(
    chat: TestClient, fake_claude: FakeAnthropic, meeting: dict[str, Any]
) -> None:
    window = {"start": "2026-10-20T00:00:00-03:00", "end": "2026-10-21T00:00:00-03:00"}
    fake_claude.script = [reply("", [("get_calendar_events", window)]), reply("Una reunión.")]

    send(chat, "¿Qué tengo mañana?")

    result = json.loads(tool_results(fake_claude.requests[1])[0]["content"])
    [event] = result["events"]
    assert event["id"] == EVENT_ID
    assert event["editable"] is True


def test_confirm_mode_holds_the_edit_until_confirmed(
    chat: TestClient,
    db: Session,
    fake_claude: FakeAnthropic,
    fake_google: FakeGoogle,
    meeting: dict[str, Any],
) -> None:
    changes = call(
        all_day=False, start="2026-10-20T17:00:00-03:00", end="2026-10-20T18:00:00-03:00"
    )
    fake_claude.script = [
        reply("", [("update_calendar_event", changes)]),
        reply("Confírmalo en la tarjeta."),
    ]

    events = send(chat, "Mueve la reunión de tesis a las 17", timezone="America/Santiago")

    [event] = of_type(events, "action")
    assert event["action"]["summary"] == (
        "Editar el evento «Reunión de tesis» (nuevo horario: el 20-10-2026 de 17:00 a 18:00) "
        "(calendario de ana.personal@gmail.com)"
    )
    assert fake_google.patched_events == []

    interaction_id, action_id = pending_action(events)
    response = chat.post(f"/chat/interactions/{interaction_id}/actions/{action_id}/confirm")

    assert response.json()["actions"][0]["status"] == "executed"
    assert meeting["start"] == {"dateTime": "2026-10-20T17:00:00-03:00"}
    [entry] = update_audits(db)
    assert entry.detail["via"] == "assistant"


def test_automatic_mode_edits_right_away(
    chat: TestClient, fake_claude: FakeAnthropic, fake_google: FakeGoogle, meeting: dict[str, Any]
) -> None:
    set_mode(chat, "automatic")
    fake_claude.script = [
        reply("", [("update_calendar_event", call(location="", title="Tesis"))]),
        reply("Listo."),
    ]

    events = send(chat, "Cambia el nombre a Tesis y quítale el lugar")

    [event] = of_type(events, "action")
    assert event["action"]["status"] == "executed"
    assert event["action"]["summary"] == (
        "Editar el evento «Reunión de tesis» (título: «Tesis», sin lugar) "
        "(calendario de ana.personal@gmail.com)"
    )
    assert fake_google.patched_events == [{"summary": "Tesis", "location": ""}]


def test_assistant_is_told_when_the_event_cannot_be_edited(
    chat: TestClient, fake_claude: FakeAnthropic, fake_google: FakeGoogle
) -> None:
    fake_google.events = [thesis_meeting(organizer={"email": "jefe@empresa.cl"})]
    fake_claude.script = [
        reply("", [("update_calendar_event", call(title="Otra"))]),
        reply("", [("update_calendar_event", call(event_id="nope", title="Otra"))]),
        reply("No puedo."),
    ]

    events = send(chat, "Renombra la reunión")

    # No card is shown for an edit that cannot run.
    assert of_type(events, "action") == []
    first = json.loads(tool_results(fake_claude.requests[1])[0]["content"])
    second = json.loads(tool_results(fake_claude.requests[2])[0]["content"])
    assert first == {"error": "event_not_editable"}
    assert second == {"error": "event_not_found"}
    assert fake_google.patched_events == []


def test_invalid_edit_is_rejected(
    chat: TestClient, fake_claude: FakeAnthropic, fake_google: FakeGoogle, meeting: dict[str, Any]
) -> None:
    set_mode(chat, "automatic")
    fake_claude.script = [
        reply("", [("update_calendar_event", call(start="2026-10-20T17:00:00-03:00"))]),
        reply("No pude."),
    ]

    events = send(chat, "Mueve la reunión")

    [event] = of_type(events, "action")
    assert event["action"]["status"] == "rejected"
    assert "all_day is required" in event["action"]["result"]
    assert fake_google.patched_events == []


def test_event_deleted_before_confirming_leaves_the_action_as_failed(
    chat: TestClient, fake_claude: FakeAnthropic, fake_google: FakeGoogle, meeting: dict[str, Any]
) -> None:
    fake_claude.script = [reply("", [("update_calendar_event", call(title="X"))]), reply("Ok.")]
    interaction_id, action_id = pending_action(send(chat, "Renombra la reunión"))
    fake_google.events = []

    response = chat.post(f"/chat/interactions/{interaction_id}/actions/{action_id}/confirm")

    assert response.json()["actions"][0]["status"] == "failed"
    assert response.json()["actions"][0]["result"] == "event_not_found"


def test_explicit_nulls_are_accepted_as_unchanged_fields(
    chat: TestClient, fake_claude: FakeAnthropic, fake_google: FakeGoogle, meeting: dict[str, Any]
) -> None:
    set_mode(chat, "automatic")
    changes = call(title="Tesis", location=None, all_day=None, start=None)
    fake_claude.script = [reply("", [("update_calendar_event", changes)]), reply("Listo.")]

    send(chat, "Renombra la reunión")

    assert fake_google.patched_events == [{"summary": "Tesis"}]


def test_event_ids_are_escaped_in_the_url() -> None:
    assert google._event_url("a/b") == f"{google.EVENTS_URL}/a%2Fb"
