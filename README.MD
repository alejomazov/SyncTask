# SyncTask

Intelligent personal productivity assistant that centralises calendar, email and task
management across Google and Microsoft, operated through natural language.

## Architecture

Three-layer client-server architecture plus an external services layer.

| Layer             | Technology                                              |
| ----------------- | ------------------------------------------------------- |
| Presentation      | React 18, TypeScript, React Router, Vite                |
| Business          | Python 3.12, FastAPI (MVC), Celery + Redis              |
| Persistence       | PostgreSQL 16, SQLAlchemy, Alembic                      |
| External services | Google Calendar, Gmail, Microsoft Graph, Claude, Gemini      |

## Project structure

```
backend/
  app/
    core/          settings and security
    db/            SQLAlchemy base and session
    models/        ORM models (Model)
    schemas/       Pydantic schemas (View)
    controllers/   API routers (Controller)
    services/      business logic
    modules/       auth, audit, ai
    integrations/  google, microsoft, llm, anthropic, gemini
    worker/        Celery app and tasks
  alembic/         database migrations
  tests/
frontend/
  src/
    routes/        React Router configuration
    modules/       today, dashboard (agenda, inbox, tasks), chat, admin
    services/      HTTP client
    components/    shared components
    types/         shared types
docker-compose.yml backend, worker, db, redis
```

## Getting started

```bash
cp .env.example .env        # then set POSTGRES_PASSWORD and the other secrets
docker compose up --build   # backend on http://localhost:8000 (docs at /docs)
```

```bash
docker compose exec backend alembic upgrade head                 # create the database schema
docker compose exec backend python -m app.scripts.create_admin   # first admin, from ADMIN_EMAIL / ADMIN_PASSWORD
```

```bash
cd frontend
npm install
npm run dev                 # frontend on http://localhost:5173
```

## Deployment

Production runs with `docker-compose.prod.yml` (Caddy serves the built frontend and proxies
`/api` to the backend) behind Cloudflare. See [deploy/README.md](deploy/README.md).

## Authentication

Users register and sign in with email and password (`/auth/register`, `/auth/login`,
`/auth/logout`, `/auth/me`). The session is a JWT stored in an `httpOnly` cookie. Accounts have
a role (`user` or `admin`) and can be disabled by setting `is_active` to false.

## Calendars and mail (Google and Microsoft)

Each user connects one or more Google accounts (Google Calendar and Gmail) and Microsoft
accounts (Outlook) from the "Cuentas conectadas" page, through the OAuth 2.0 authorization code
flow. Google is asked for `calendar.readonly`, `calendar.events`, `gmail.readonly` and
`gmail.send`; Microsoft for `User.Read`, `Calendars.ReadWrite`, `Mail.Read`, `Mail.Send` and
`offline_access`. Tokens are stored encrypted with AES-256-GCM; events and emails are never
stored and are read from the provider on demand (`/calendar/events`, `/mail/messages`).
Accounts connected before a permission existed keep working and show "Falta permiso …" until
the user authorizes them again.

Calendar:

- Events are created in the primary calendar from the "Nuevo evento" form of the "Agenda"
  page (`POST /calendar/events`) or by asking the assistant. They are timed or all-day and
  carry no guests.
- Events the user organizes can be edited (`PATCH /calendar/events/{account}/{event}`). When
  they have guests, the guests are told of the change, and the assistant always asks for
  confirmation first. Events organized by someone else cannot be edited.
- Invitations from other people can be accepted, declined or tentatively accepted
  (`POST /calendar/events/{account}/{event}/response`); the organizer receives the answer.
- Events cannot be deleted, and guests cannot be added or removed.

Mail:

- The "Bandeja" page shows the latest inbox messages of every connected account, and the
  assistant can list and read them.
- New plain-text emails can be sent (`POST /mail/messages`) and emails can be answered to the
  sender or to everyone, in the same conversation
  (`POST /mail/messages/{account}/{message}/reply`). Attachments are not supported, an email
  has at most 10 recipients, and a user can send at most 20 emails per hour.
- The assistant always asks for confirmation before sending or answering, whatever the
  execution mode, and points out recipients the user never wrote.
- Email text is written by third parties, so the assistant treats it as data: after it reads
  mail, every action of that instruction waits for the user's confirmation, even in automatic
  mode.

Every created or edited event, answered invitation and sent email is recorded in the audit log
(recipients and subject, never the text of the email).

Setup in Google Cloud Console:

1. Create a project and enable the Google Calendar API and the Gmail API.
2. Configure the OAuth consent screen (external, testing), add the `calendar.readonly`,
   `calendar.events`, `gmail.readonly` and `gmail.send` scopes and add the test users.
3. Create an OAuth client of type "Web application" with the redirect URI
   `http://localhost:8000/integrations/google/callback`.
4. Set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` and `TOKEN_ENCRYPTION_KEY` in `.env`, then
   restart the backend.

Setup in Microsoft Entra ID (Azure portal):

1. Register an application for "Accounts in any organizational directory and personal
   Microsoft accounts".
2. Add the Web redirect URI `http://localhost:8000/integrations/microsoft/callback`.
3. Under "API permissions", add the delegated Microsoft Graph permissions `User.Read`,
   `Calendars.ReadWrite`, `Mail.Read`, `Mail.Send` and `offline_access`.
4. Create a client secret and set `MICROSOFT_CLIENT_ID`, `MICROSOFT_CLIENT_SECRET`,
   `MICROSOFT_REDIRECT_URI` and `MICROSOFT_TENANT` in `.env`, then restart the backend.

## Tasks

The internal task manager has its own page ("Tareas"); the "Hoy" page combines today's
meetings, urgent tasks and unread mail. Each user creates, edits,
completes, reopens and deletes their own tasks (`/tasks`); every operation is recorded in the
audit log.

## Assistant chat

Each user chooses the model of the assistant in "Configuración" and stores their own API key
for its provider: Claude (Anthropic, official `anthropic` SDK) or Gemini (Google, official
`google-genai` SDK). Keys are verified with the provider and stored encrypted with
AES-256-GCM. Both providers sit behind a common session interface
(`app/integrations/llm`), so the assistant logic is the same for either. Replies are streamed
as Server-Sent Events.

The model never changes data directly: it proposes actions through strict tools (list, create,
edit, complete and delete tasks; read the calendar and create events; read mail). Every proposed action is validated against
its format before running. Depending on the user's execution mode, actions that modify data
wait for confirmation or run immediately; deleting a task always asks for confirmation. Each
instruction is stored as an interaction with its proposed actions and their outcome.

Users can also write their own instructions in "Configuración" (up to 2000 characters) on how
the assistant should answer and summarise their tasks and calendars. The text is added to the
system prompt of either provider as style preferences: it changes tone, length, order and
language, but not the rules above.

## Administration

The `/admin` view is restricted to the `admin` role. It lists accounts, creates regular accounts and enables or disables
them (`/admin/users`), and shows the audit log (`/admin/audit-logs`), which records account
registration, sign-in, sign-out, account status changes and account connections. The
connections tab shows the status of every user's connected accounts, never their tokens.

## Development

```bash
# Backend
cd backend
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .

# Database migrations (inside the backend container)
docker compose exec backend alembic upgrade head

# Frontend
cd frontend
npm run lint && npm run format:check && npm run build
```

## Branching

`main` (stable) ← `develop` (integration) ← `feature/*`
