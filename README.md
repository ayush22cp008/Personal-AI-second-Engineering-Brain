# Personal AI Engineering Brain

The Next.js frontend provides a conversation sidebar and create, list, open, and history flows. The FastAPI backend provides persistent conversations, an asynchronous generation queue, health, and a development-only model check.

M4-S1D/S2/S3 was accepted after isolated PostgreSQL verification at `0003_generation_queue`. The S4 browser foundation uses mocked responses for its frontend tests. Persistent browser testing and main-database readiness require separate approval.

## Local setup boundaries

- Use Node.js 20+ and Python 3.11+ with the existing backend virtual environment. Use isolated PostgreSQL 19 on loopback port 5433 for separately authorized database verification.
- The local services have no authentication or user isolation. Bind both to loopback. The API requires the exact HTTP Host `127.0.0.1:8000`; the exact allowed frontend origin defaults to `http://127.0.0.1:3000`. Set `FRONTEND_ORIGIN` explicitly to change the one allowed loopback origin. CORS allows GET/POST with JSON and no credentials. Unsafe browser requests require an approved origin and JSON; native origin-less callers remain supported. API-hosted documentation may make same-origin JSON requests.
- Runtime configuration examples are in `backend/.env.example` and `frontend/.env.example`. For future authorized runtime use, `DATABASE_URL` uses the synchronous `postgresql+psycopg` driver and percent-encoded credentials. `GROQ_API_KEY` is backend-only; the currently approved/default model is `openai/gpt-oss-120b`. Runtime model and database credentials must not be committed or printed.
- In local mode, `APP_ENV=development` enables the stateless `/api/v1/dev/model-check` endpoint. Avoid verbose SDK/HTTP body logging, including `GROQ_LOG=debug`. Keep private messages, connection URLs and credentials out of Git and screenshots.

### S4 local commands

Run frontend checks from `frontend` with `npm ci`, `npm test`, `npm run build`, and `npm run typecheck`. The component checks use mocked Fetch responses.

From `backend/`, install backend runtime dependencies into the local virtual environment with `python -m pip install -r requirements.txt`. In a separate test environment, use `python -m pip install -r requirements-test.txt` to install the runtime dependencies and pytest. Run the database-backed regression only under the isolated PostgreSQL procedure below.

For an authorized local browser session, start the frontend from `frontend` with `npm run dev` and open `http://127.0.0.1:3000`. Start the backend separately from `backend` with `python -m uvicorn app.main:app --host 127.0.0.1 --port 8000` in the backend virtual environment. The browser uses `NEXT_PUBLIC_API_BASE_URL=http://127.0.0.1:8000`. Use only the approved test configuration for that session.

## Protected hosting

Keep local mode on loopback. Enable hosted mode explicitly on each service with the following environment variables.

| Service | Settings |
|---|---|
| Next.js on Vercel, project root `frontend/` | `NEXT_PUBLIC_APP_MODE=hosted`, `FRONTEND_ORIGIN` (exact canonical HTTPS browser origin), `HOSTED_API_ORIGIN` (exact HTTPS API origin), `HOSTED_GATEWAY_TOKEN` (server-only). Omit `NEXT_PUBLIC_API_BASE_URL`. |
| FastAPI on Render, root `backend/` | `APP_MODE=hosted`, the same `FRONTEND_ORIGIN`, `HOSTED_API_AUTHORITY` (the DNS hostname from `HOSTED_API_ORIGIN`), the same `HOSTED_GATEWAY_TOKEN`, `DATABASE_URL`, `GROQ_API_KEY` and the approved `GROQ_MODEL`. |

Use a shared gateway token generated from at least 32 random bytes, encoded as unpadded base64url. Set it in the two services' secret settings. Keep the API origin, token, database URL and Groq key server-side. The browser calls relative `/api/v1` routes using its same-origin Vercel session. The gateway sends only the permitted path, pagination query, JSON write data, the configured write origin and its own authorization header to FastAPI. It gives upstream requests an eight-second budget and disables caching. After uncertain delivery, check history before any explicit same-key retransmission.

Use Vercel Authentication with **All Deployments** protection for the private project. Check every assigned hostname, including generated deployment URLs and aliases, for an unauthenticated denial on both the page and its gateway routes. Use the configured canonical origin during authenticated verification. The gateway validates route, method and origin. The edge protection must enforce browser access before the request reaches Next.js. All approved viewers share the hosted conversation history. [Vercel Deployment Protection](https://vercel.com/docs/deployment-protection)

Use `npm ci` and `npm run build` for the Vercel project. Use `pip install -r requirements.txt` as the Render build command and `uvicorn app.main:app --host 0.0.0.0 --port "$PORT" --workers 1` as its start command. Run one always-on API instance with its lifespan workers. Verify that the platform health check reaches `GET /api/v1/health` with the approved API Host. That route returns only status. Hosted API docs and developer endpoints are disabled, and application routes require the gateway credential. Provisioning, database migration, deployment and hosted provider verification are separate checkpoints. [Render FastAPI hosting](https://render.com/docs/deploy-fastapi)

The intended Render interpreter is CPython `3.11.18` on Linux x86_64, set with `PYTHON_VERSION=3.11.18` at protected staging. Local dependency verification uses CPython `3.11.7` on Windows AMD64. Render installs only `requirements.txt`. Verify the actual Linux interpreter, resolved distributions and native wheels, then run `pip check` and an advisory scan in that staged environment before acceptance. [Render Python version configuration](https://render.com/docs/python-version)

## Isolated PostgreSQL cutover (separate approval required)

The migration chain is `0001_initial -> 0002_align_check_names -> 0003_generation_queue`. 0003 adds generation identity, admission/ordering and failure metadata without a separate job table. It must be applied only as part of a coherent cutover; the old synchronous writer is not compatible. No generic head upgrade, downgrade, mixed writer, production launch or main database test is permitted here.

The test fixture requires an explicit process environment `TEST_DATABASE_URL` (no .env or runtime URL fallback). It accepts only `postgresql+psycopg`, localhost or 127.0.0.1:5433, `personal_ai_brain_test`, role `personal_ai_app`, no URL query parameters. A read-only strict guard verifies PG19, exact 0003 catalog and zero rows before any fixture mutation; it cleans up only test-owned conversations/messages, checks registered worker termination and verifies schema/zero rows again. Missing URL or guard mismatch fails rather than skipping. All integration model calls use explicit fakes. Run database-backed tests only under the separately authorized isolated verification procedure. The accepted migration evidence covers the fresh chain, legacy preservation, and rejection of unresolved legacy rows on disposable PG19 targets.

## API summary

| Method and path | Behavior |
|---|---|
| `GET /api/v1/health` | Health independent of DB/model availability. |
| `POST /api/v1/conversations` | Create empty conversation with body `{}`. |
| `GET /api/v1/conversations` | Metadata and message counts only; limit 1–100 (default 20), offset 0–9,223,372,036,854,775,807 (default 0). |
| `GET /api/v1/conversations/{conversation_id}` | Persisted history in created_at/id order; authoritative snapshot for reconciliation. |
| `POST /api/v1/chat` | Required UUID conversation_id and idempotency_key plus strict trimmed text message, 1–4000 characters, no NUL or extra fields. New/ongoing compatible submission: 202; completed compatible replay: 200. |
| `POST /api/v1/messages/{message_id}/retry` | Explicit Retry of stored user text, no required body. 202 for scheduled work; state conflicts 409. |
| `POST /api/v1/dev/model-check` | Development-only stateless model check, message body. |

### Send, replay and Retry

Send requires a client-generated UUID key created once per intent and reused only with the same conversation and normalized text. A new UUID means a distinct submission even for identical text. A new Send durably allocates a server UUID and sequence, commits PENDING before the acknowledgement, and generates asynchronously. The exact 202 response fields are `conversation_id`, `message_id`, `idempotency_key` (nullable only for legacy Retry), `status` (PENDING or PROCESSING), `work_state`, `retry_eligible`, `created_at`. New admission is PENDING/QUEUED. There is no new polling route: reconcile via conversation history. 202 describes a durable snapshot, not a promise of start or completion.

Compatible replay never touches or generates again: QUEUED, RUNNING, RECOVERY_REQUIRED and RECOVERY_QUEUED return 202, a completed submission returns 200 with original `user_message` and linked `assistant_message` (IDs, role, content, status, timestamps and assistant link), and FAILED returns 409 SUBMISSION_FAILED. Different payload or conversation for a known key returns 409 IDEMPOTENCY_CONFLICT without revealing its owner. Replay and non-mutating conflicts precede capacity and worker availability.

One conversation may hold at most five PENDING messages, plus one PROCESSING owner or reserved head. The idle PENDING head counts toward five. Explicit Retry of FAILED returns the same user ID/key/text/created_at at the tail with a new sequence/time, subject to capacity. PENDING or reserved PROCESSING Retry is a no-op 202. Fresh PROCESSING, COMPLETED and assistant messages conflict. A token-bearing PROCESSING message becomes eligible at age >=150 seconds (database clock): explicit Retry reserves that same head, clears the old attempt/time, fences the old result immediately, and returns PROCESSING/RECOVERY_QUEUED even when five PENDING wait behind it. There is no automatic lease recovery.

History retains existing message fields and adds nullable idempotency_key, nullable work_state, retry_eligible, nullable failure `{code, provider_retryable}`. Terminal and assistant work_state is null; assistant retry eligibility is false; legacy FAILED can have null failure and remains eligible. Failure metadata is normalized and does not contain raw provider details. The sequence, attempt token and processing time are internal.

### Chat and Retry errors

Chat/Retry error body has exactly seven fields: error_code, message, retryable, message_id, status, retry_eligible, failure. Unknown committed facts are null. Other persistent and dev validation errors retain the original five-field shape; dev model errors retain detail.

| HTTP | Code | Meaning |
|---|---|---|
| 422 | INVALID_REQUEST | Invalid input, no private rejected value echoed. |
| 404 | CONVERSATION_NOT_FOUND / MESSAGE_NOT_FOUND | Requested target absent. |
| 409 | IDEMPOTENCY_CONFLICT / SUBMISSION_FAILED / MESSAGE_STATE_CONFLICT | Conflict, failed replay requires explicit Retry, or state is ineligible. |
| 429 | QUEUE_FULL | Known refusal, no admission/counter change. |
| 503 | WORKERS_UNAVAILABLE / DATABASE_UNAVAILABLE | Known refusal or database unavailable, safe error. |
| 503 | SUBMISSION_OUTCOME_UNKNOWN | Commit not confirmed; reconcile history before any new action. |
| 500 | DATABASE_ERROR | Safe unexpected database/integrity error; no raw SQL or credentials. |

For unconfirmed Send, retryable=true means reconcile and reuse **the same key and immutable normalized payload only**; no speculative ID or state is returned. Unconfirmed Retry has retryable=false: first check authoritative history and consciously decide whether another explicit Retry is eligible. Do not automatically retransmit Retry, including on ambiguous transport failure. A proven refusal can be reattempted consciously after checking eligibility. Provider retryable is diagnostic metadata, not permission to repeat a POST. OpenAPI exposes 202/200 on Send, only 202 success on Retry, and their route-specific error models.

## Generation lifecycle and limitations

One supported local backend process has exactly two generation worker threads from app lifespan, each with an independent lazy manager/session pool and a fresh model service per attempt. Eligible oldest heads across conversations are claimed with conversation-row locking/SKIP LOCKED and revalidated; one durable owner per conversation, no same-conversation overtaking. Claims commit before inference and no database session/connection is held while calling the model or sleeping. Database transactions are READ COMMITTED with local 1s lock and 3s statement timeouts; pool wait 2s and connection timeout 5s are engineering defaults, not end-to-end guarantees.

A live busy worker counts as available; new mutation admissions fail closed when not started, stopping or no worker alive. If availability changes after check/commit, durable work stays accepted. Idle polling and bounded fault backoff do not depend on wake events. Restart scans PENDING/reserved heads; token-bearing owners (including orphans) block only their own conversation. Shutdown stops new dispatch and uses a shared five-second join budget; a committed claim may still finish, and uncooperative threads are not killed/replaced or assigned another cohort. Claims are never blanket-reset.

Only the current user message is sent to the model, not history. The default SDK timeout per attempt is 30s; default total scheduling budget is 90s (configurable up to 120s), maximum two automatic adapter retries; retry-after cap at most 30s. An in-flight synchronous SDK call can exceed the budget. A valid late reply can persist if its token still owns the user; superseded success/failure writes nothing. Success atomically saves the user completion and unique linked assistant; failure stores normalized metadata without an assistant. Uncertain/failed finalization never causes re-inference by that attempt. Exactly-once provider calls, hard cancellation, automatic stale retry and multi-process worker topology are not guaranteed/supported. Frontend chat experience and browser verification remain pending.
