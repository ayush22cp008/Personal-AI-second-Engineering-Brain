# Personal AI Engineering Brain

The frontend is a minimal Next.js and TypeScript landing page. The FastAPI backend provides health checks, a Groq-backed model integration, and PostgreSQL-backed conversations, chat history, and message retry. The two applications start independently.

## Local setup

Use Node.js 20+ and Python 3.11+. The backend uses PostgreSQL 19 for persistence and integration tests. Keep both applications on loopback. The backend has no authentication or user isolation and must not be exposed to other machines or the public internet.

### Backend

From the repository root in PowerShell:

```powershell
Set-Location backend
if (-not (Test-Path -LiteralPath .venv\Scripts\python.exe)) { python -m venv .venv }
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath .env.example -Destination .env }
$env:APP_ENV = 'production'
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Health is available at `http://127.0.0.1:8000/api/v1/health` without a database or model key. Interactive API documentation is at `http://127.0.0.1:8000/docs`. In this local setup, production mode disables the temporary model check endpoint. To enable that endpoint for local development, set `APP_ENV=development` before starting the backend. This setting does not provide access controls.

Set `DATABASE_URL` in the ignored `backend/.env` or in the backend process environment if you intend to run persistence endpoints. Use the synchronous `postgresql+psycopg` driver and percent-encode URL credentials. Configure `GROQ_API_KEY` locally for authorized live generation. The current approved model and default `GROQ_MODEL` is `openai/gpt-oss-120b`. The backend takes one operator-selected nonempty model ID for all requests.

Keep credentials, database URLs, and private messages out of Git, logs, and screenshots. Use only identifiers in URLs, since access logs can record paths and queries. Avoid `GROQ_LOG=debug` and verbose HTTP body logging, which can log prompts or replies.

### Frontend

From the repository root in a separate PowerShell terminal:

```powershell
Set-Location frontend
npm install
if (-not (Test-Path -LiteralPath .env.local)) { Copy-Item -LiteralPath .env.example -Destination .env.local }
npm run dev -- --hostname 127.0.0.1
```

Open `http://127.0.0.1:3000`. Run `npm run build` for a local production build. The frontend does not yet provide a chat UI.

## PostgreSQL and integration tests

Use the PostgreSQL 19 instance on `localhost:5433`. For the isolated test environment, have the local database administrator provision `personal_ai_brain_test` owned by the `personal_ai_app` role. Use the administrator's approved password setup and grant only the access needed for the isolated database. Do not use a shared database or existing data as test fixtures.

Set `TEST_DATABASE_URL` explicitly in the local `backend/.env` or test process. The test guard requires `postgresql+psycopg`, host `localhost` or `127.0.0.1`, port `5433`, database `personal_ai_brain_test`, role `personal_ai_app`, and no URL query parameters. It verifies the actual connection identity, PostgreSQL major version 19, the expected public tables, columns, constraints, indexes, Alembic revision `0002_align_check_names`, including the ten PostgreSQL 19 NOT NULL constraints, and empty conversation and message tables. The suite cleans up its own fixture rows. The integration fixture uses `TEST_DATABASE_URL` exclusively.

### Initial migration of a new, approved isolated database

The application starts without running migrations. An existing test database at `0001_initial` requires a separately approved F4 rename-only migration before integration verification. Do not use the fresh-database command for that existing database. Run the command below only after explicitly confirming approval to migrate a newly provisioned, empty isolated test DB. It validates the exact URL and actual connection identity, and refuses an existing public table or an Alembic configuration override. The main development database is outside these instructions.

From `backend`:

```powershell
@'
import os
from alembic import command
from alembic.config import Config
from dotenv import dotenv_values
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

raw = os.environ.get("TEST_DATABASE_URL") or dotenv_values(".env").get("TEST_DATABASE_URL")
try:
    url = make_url(raw or "")
    if (
        (url.drivername, url.port, url.database, url.username)
        != ("postgresql+psycopg", 5433, "personal_ai_brain_test", "personal_ai_app")
        or url.host not in {"localhost", "127.0.0.1"}
        or url.query
    ):
        raise ValueError("Unexpected test URL target.")
    config = Config("alembic.ini")
    if config.get_main_option("sqlalchemy.url"):
        raise ValueError("Unexpected Alembic URL override.")
    engine = create_engine(url, hide_parameters=True)
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            database, role, port, version = conn.execute(text(
                "SELECT current_database(), current_user, inet_server_port(), "
                "current_setting('server_version_num')::int"
            )).one()
            if (
                (database, role, port) != ("personal_ai_brain_test", "personal_ai_app", 5433)
                or not 190000 <= version < 200000
                or inspect(conn).get_table_names(schema="public")
            ):
                raise ValueError("Unexpected test database identity or existing tables.")
    finally:
        engine.dispose()
except Exception:
    raise SystemExit("Isolated migration target verification failed.") from None

config.set_main_option("sqlalchemy.url", raw.replace("%", "%%"))
command.upgrade(config, "0002_align_check_names")
'@ | .\.venv\Scripts\python.exe -
```

Only after separate approval for database-backed regression, from `backend`, verify the aligned schema and exercise it using the guarded backend suite:

```powershell
.\.venv\Scripts\python.exe -m pytest -q -ra --tb=short --no-showlocals
.\.venv\Scripts\python.exe -m pip check
```

A missing `TEST_DATABASE_URL` skips PostgreSQL tests. Verify zero skips when collecting integration evidence. The automated model tests use fakes.

## API summary

| Method and path | Behavior |
|---|---|
| `GET /api/v1/health` | Health without a database or model call. |
| `POST /api/v1/conversations` | Create an empty conversation using a JSON body of `{}`. |
| `GET /api/v1/conversations` | Metadata and message counts only. `limit` is 1–100 (default 20). `offset` is 0–9,223,372,036,854,775,807 (default 0), the PostgreSQL signed 64-bit range for nonnegative offsets. |
| `GET /api/v1/conversations/{conversation_id}` | Retrieve conversation metadata and persisted history. |
| `POST /api/v1/chat` | Send JSON with `conversation_id` and `message`. The text is trimmed and must be 1–4,000 characters, with no NUL character. The user message is saved before generation. |
| `POST /api/v1/messages/{message_id}/retry` | Retry the same user message using its stored text. No request body is needed. A failed message is eligible immediately, pending after 30 seconds, and processing after 150 seconds. Ineligible states return 409. |
| `POST /api/v1/dev/model-check` | Development-only stateless model check with a `message` body. |

Persistent route errors and dev model-check validation errors (422) have `error_code`, `message`, `retryable`, `message_id`, and `status`. Validation errors use `INVALID_REQUEST`, with `retryable=false` and nullable fields set to null. The dev route keeps its existing model error response under `detail`.

Only the current user message is sent to the model. Chat and retry responses may mark a transient failure as manually retryable, including a rate limit or upstream outage with a long Retry-After. Retry later using the stored message ID if available. The flag does not guarantee immediate success. The model adapter stops automatic retries when Retry-After exceeds the configured cap of at most 30 seconds. There is no background retry.

The default SDK timeout per attempt is 30 seconds. The default total scheduling budget is 90 seconds, configurable up to 120 seconds, with at most two automatic retries. Budget checks constrain new attempts and retry sleeps. An in-flight synchronous SDK call can exceed the budget. A valid late reply can persist while its attempt still owns the message. Lease recovery can start another model call, and only the current attempt can save a result. The database enforces at most one saved assistant reply per user message.
