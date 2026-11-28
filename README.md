# SetuHaul Driver Chat Service

A FastAPI service that lets truck drivers sign in with their mobile
number, report delays, check appointment slots and book warehouse dock
appointments over chat. An LLM (via OpenRouter) drives the conversation,
but every side effect (ETA updates, slot holds, bookings) goes through a
transaction-safe service layer (`app/service.py`). The model never
touches the database directly.

```
Browser (app/static/index.html)
   │  phone + password                          session cookie
   ▼                                                  │
POST /auth/login ──► Amazon Cognito (InitiateAuth)    │
   │  ◄── ID + refresh tokens (httpOnly cookies) ─────┘
   ▼
POST /chat ──► current_driver()  verifies the ID token (JWKS) → custom:driver_id
                 │
                 ▼
           app/agent.py  LLM tool loop (OpenRouter)
                 │
                 ▼
           app/tools_schema.py  ownership check: shipment/hold must belong to this driver
                 │
                 ▼
           app/service.py  transactions on SQLite (data/setuhaul_freight_operations.db)
```

## Prerequisites

- Python 3.13+ (developed on 3.14)
- An [OpenRouter](https://openrouter.ai/) API key
- An AWS account with a Cognito user pool. See [AWS / Cognito setup](#aws--cognito-setup).
- The seeded SQLite database `data/setuhaul_freight_operations.db` is
  committed. It holds synthetic demo data (fake drivers, shipments,
  facilities), not real operational data.

## Setup

### 1. Create the virtualenv

`venv/` is not committed; create it locally:

```bash
cd setuhaul_logistics_agent
python3 -m venv venv
venv/bin/python -m pip install --upgrade pip
venv/bin/python -m pip install -r requirements.txt
```

If you will provision driver accounts (step 4), install the admin extras
too:

```bash
venv/bin/python -m pip install -r requirements-admin.txt
```

> Commands in this README call `venv/bin/python -m <tool>` explicitly,
> so they work even if your shell has a different venv activated.
> `source venv/bin/activate` followed by plain `uvicorn` / `pytest` also
> works once the venv is healthy (see [Troubleshooting](#troubleshooting)).

### 2. Configure `.env`

```bash
cp .env.example .env
```

| Variable | Required | Example / notes |
|---|---|---|
| `OPENROUTER_API_KEY` | yes | `sk-or-v1-…` |
| `OPENROUTER_BASE_URL` | no | `https://openrouter.ai/api/v1` (default) |
| `OPENROUTER_MODEL` | no | any tool-calling model slug from [openrouter.ai/models](https://openrouter.ai/models), e.g. `anthropic/claude-sonnet-4.5` |
| `COGNITO_REGION` | yes | `ap-southeast-2` |
| `COGNITO_USER_POOL_ID` | yes | `ap-southeast-2_XXXXXXXXX` |
| `COGNITO_CLIENT_ID` | yes | from the app client |
| `COGNITO_CLIENT_SECRET` | yes | from the app client ("Show client secret") |
| `DEFAULT_COUNTRY_CODE` | no | `+91` (default), prefixed to bare 10-digit mobile numbers |
| `SETUHAUL_DB_PATH` | no | override the SQLite file path (tests use this) |

`.env` is gitignored. Never commit it.

### 3. Database

Nothing to do for local dev. `data/setuhaul_freight_operations.db` is
ready to use. `data/migration_001_holds_and_idempotency.sql` documents
the holds/idempotency schema addition already applied to that file.

### 4. Provision driver accounts in Cognito (one time)

There is no public sign-up: operations creates one Cognito user per
driver. This needs an **admin** AWS profile, because the running app
itself needs no AWS credentials.

```bash
aws login --profile <admin-profile>        # if your session expired
AWS_PROFILE=<admin-profile> venv/bin/python scripts/provision_drivers.py --dry-run
AWS_PROFILE=<admin-profile> venv/bin/python scripts/provision_drivers.py
```

- You are prompted (hidden input) for the password to set. You can also
  pass it in `DEMO_DRIVER_PASSWORD`. The pool policy requires 8+
  characters with an uppercase letter, a lowercase letter, a number and
  a symbol.
- Each row in `drivers` becomes a user with username = phone in E.164
  and `custom:driver_id` set, e.g. `+919000010001` → `DRV001`.
- Re-running is safe: existing users are skipped. Use `--only DRV001`
  to limit it and `--reset-password` to set the password again.
- No SMS is sent (`MessageAction=SUPPRESS`).

## Running the service

```bash
venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Check it's up:

```bash
curl http://127.0.0.1:8000/health
# {"status":"ok"}
```

### Using the chat UI

1. Open <http://127.0.0.1:8000/>.
2. Sign in with a driver's mobile number. `+91` is shown in front of the
   field, so type e.g. `9000010001` (DRV001, Rajesh Kumar). Use the
   password set during provisioning.
3. You land in that driver's chat with their history restored. The
   header shows the driver's name and ID; **Sign out** ends the session.

Sessions survive page reloads. When the ID token expires (60 min) it is
refreshed silently from the refresh token (30 days).

## API reference

| Method & path | Auth | Purpose |
|---|---|---|
| `POST /auth/login` | none | `{phone, password}` → sets session cookies, returns `{driver_id, driver_name}`, or `{challenge: "NEW_PASSWORD_REQUIRED", session, phone}` |
| `POST /auth/new-password` | none | `{phone, session, new_password}` → completes the challenge and signs in |
| `GET /auth/session` | cookie (optional) | always 200: `{authenticated, driver_id?, driver_name?}`. Refreshes an expired token server-side. Used by the UI on load. |
| `POST /auth/refresh` | refresh cookie | issue a new ID token |
| `POST /auth/logout` | cookie | revoke the refresh token, clear cookies |
| `GET /auth/me` | session | the signed-in driver |
| `POST /chat` | session | `{message}` → `{thread_id, reply, escalated}` |
| `GET /chat/history` | session | the driver's latest thread and its messages |
| `GET /health` | none | liveness check |

"Session" means the `sh_id` httpOnly cookie set by `/auth/login`, or an
`Authorization: Bearer <Cognito ID token>` header.

The driver is always taken from the verified token, never from the
request body or URL. Example with curl and a cookie jar:

```bash
curl -c jar -X POST http://127.0.0.1:8000/auth/login \
  -H "Content-Type: application/json" \
  -d '{"phone": "9000010003", "password": "<password>"}'

curl -b jar -X POST http://127.0.0.1:8000/chat \
  -H "Content-Type: application/json" \
  -d '{"message": "I am running late, whats going on with my shipment?"}'
```

```json
{"thread_id": "THR-…", "reply": "...", "escalated": false}
```

- Conversation state is keyed by the signed-in driver and persisted in
  `chat_threads` / `chat_messages`. A thread leaves the "active" set
  once it is resolved or escalated to a human.
- Every tool call the agent makes is checked against the signed-in
  driver. A `shipment_id` or `hold_id` that belongs to another driver
  is refused with `Forbidden` (`app/tools_schema.py`).

## How authentication works

- `POST /auth/login` calls Cognito `InitiateAuth` (`USER_PASSWORD_AUTH`)
  from the server with
  `SECRET_HASH = Base64(HMAC-SHA256(client_secret, username + client_id))`,
  so the client secret never reaches the browser.
- Tokens are stored as **httpOnly, SameSite=Strict** cookies (`Secure`
  when served over HTTPS). The refresh token is scoped to `/auth`.
- Every protected request verifies the ID token locally against the
  pool's JWKS: RS256 signature, issuer, audience = our client ID, expiry,
  and `token_use == "id"`. It then reads `custom:driver_id`, and the
  driver must exist in `drivers` and not be `SUSPENDED` / `INACTIVE`.
- A wrong password and an unknown number return the same message, so
  mobile numbers can't be enumerated.

## AWS / Cognito setup

Full click-by-click steps are in [PLAN.md](PLAN.md) under "AWS Setup Guide". In short:

1. **Cognito → Create user pool**: Traditional web application, sign-in
   identifier **Phone number** (optionally Email), **self-registration off**.
2. **Sign-up → Custom attributes**: add `driver_id` (String).
3. **App client**:
   - Enable `ALLOW_USER_PASSWORD_AUTH` and `ALLOW_REFRESH_TOKEN_AUTH`.
   - Under attribute permissions, untick **Write** for `custom:driver_id`.
   - Copy the client ID and secret.
4. Put the four `COGNITO_*` values in `.env`, then run the provisioning
   script (setup step 4).

## Running tests

```bash
venv/bin/python -m pytest -q
```

- Tests run against a private copy of the seeded DB (`tests/conftest.py`),
  so your working `data/*.db` is never modified.
- Auth tests sign tokens with a locally generated RSA key, so no network
  or real Cognito pool is needed.

| File | Covers |
|---|---|
| `tests/test_concurrency.py` | many simultaneous bookings for one slot: exactly one wins |
| `tests/test_auth.py` | token verification (expired, wrong audience/issuer/key, access token), phone normalisation, login cookies, `/auth/session`, cross-driver tool refusal |

## Deploying (Render)

`render.yaml` defines a free web service.

1. In the [Render dashboard](https://dashboard.render.com/), choose
   **New + → Blueprint** and point it at this repo.
2. When prompted, fill in the `sync: false` secrets: `OPENROUTER_API_KEY`,
   `COGNITO_USER_POOL_ID`, `COGNITO_CLIENT_ID` and `COGNITO_CLIENT_SECRET`.
   `OPENROUTER_BASE_URL`, `OPENROUTER_MODEL` and `COGNITO_REGION` are preset.
3. Deploy. Render runs `pip install -r requirements.txt`, then
   `uvicorn app.main:app --host 0.0.0.0 --port $PORT`.

Concurrent drivers are safe: `app/service.py` uses `BEGIN IMMEDIATE`
transactions and unique indexes, so two drivers racing for one dock
slot can't double-book it.

**Free-tier caveats:**
- The instance sleeps after about 15 minutes idle and cold-starts on the
  next request.
- Disk is ephemeral. A redeploy or cold start resets
  `data/setuhaul_freight_operations.db` to its committed seed state.
  For durable bookings, use a persistent volume or an external database.

## Project layout

```
app/
  main.py              FastAPI app: /auth/*, /chat, /chat/history, /health; serves app/static/
  auth.py              Cognito sign-in (server-side), JWKS token verification, current_driver dependency
  agent.py             Conversation loop: system prompt, LLM tool-calling via OpenRouter
  tools_schema.py      Tool schemas, per-driver ownership check, dispatcher to service.py
  service.py           Transaction-safe business logic (the only DB writer)
  db.py                SQLite connection / BEGIN IMMEDIATE transaction helpers
  config.py            Loads OPENROUTER_* and COGNITO_* from .env
  errors.py            Typed service errors returned to the model
  ids.py               Prefixed ID generator
  static/index.html    Browser UI: sign-in, new-password step, chat
data/
  setuhaul_freight_operations.db           seeded SQLite DB (synthetic demo data)
  migration_001_holds_and_idempotency.sql  holds/idempotency schema addition
scripts/
  provision_drivers.py  one-off: create a Cognito user per driver (admin AWS profile)
tests/
  conftest.py           per-test copy of the seed DB
  test_concurrency.py   slot-booking race coverage
  test_auth.py          auth and authorization coverage
somifde/somifde.ipynb   scratch notebook, not used by the app
.env.example            template for .env
requirements.txt        runtime dependencies
requirements-admin.txt  + boto3 / botocore[crt] for the provisioning script
render.yaml             Render Blueprint
PLAN.md                 implementation plan and AWS setup guide
TODO.md                 project backlog
```

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `ModuleNotFoundError: No module named 'jwt'`, with a traceback through some *other* project's `venv/` | The venv was copied from another folder, so its scripts (`uvicorn`, `pip`, `activate`) still point to the old location | Rebuild in place: `python3 -m venv --clear venv`, then reinstall the requirements. Open a new terminal, and in VS Code run **Python: Select Interpreter** → `./venv/bin/python`. Check with `which uvicorn`. |
| `pip install` succeeds but the package is still missing | Same stale-venv problem | Install with `venv/bin/python -m pip install …` |
| Login says "Invalid session" right after a correct password | The JWKS fetch failed (e.g. `CERTIFICATE_VERIFY_FAILED` on python.org macOS builds) | Already handled: `app/auth.py` uses certifi's CA bundle. Make sure `certifi` is installed. |
| "Login is not configured on the server (missing …)" | `COGNITO_*` not set | Fill them in `.env` and restart the server |
| Login always "Incorrect mobile number or password" | Wrong password, or the user isn't provisioned | Re-run `provision_drivers.py --only DRVxxx --reset-password` |
| Cognito error about `USER_PASSWORD_AUTH` not enabled | App client auth flow off | Enable `ALLOW_USER_PASSWORD_AUTH` on the app client |
| `MissingDependencyException: botocore[crt]` when provisioning | `aws login` credentials need the CRT extra | `venv/bin/python -m pip install -r requirements-admin.txt` |
| Chat replies with a 500 | `OPENROUTER_API_KEY` missing or invalid | Set a valid key in `.env` |
