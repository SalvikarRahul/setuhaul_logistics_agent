# SetuHaul Driver Agent

SetuHaul is a B2B logistics company. Every day **15–25 of its 280–360 truck
loads hit a problem**: a breakdown, traffic, or a driver running late.
These trucks miss their dock slot at the warehouse and wait hours for a
new one. Today 5 coordinators per shift sort this out by phone.

This service handles that workflow:

- **Drivers** sign in with their mobile number and chat in their own
  language. They report what happened, get the best new dock slots,
  and book one.
- **Coordinators** use a console (`/ops.html`). They see which
  appointments are about to be missed, message drivers, re-plan a
  facility, and approve priority swaps.

Both sign in on one page (`/`). It explains the application and has a
**Driver | Coordinator** sign-in card.

An LLM (via OpenRouter) **only handles the conversation**. Everything
that decides something is deterministic code you can test:

- slot scheduling
- language detection
- escalation rules
- PII redaction
- per-driver authorization

Every database write goes through a transaction-safe service layer.

## Contents

- [Quick start](#quick-start)
- [Architecture](#architecture)
- [Setup](#setup)
- [Running and demo walkthrough](#running-and-demo-walkthrough)
- [How decisions are made](#how-decisions-are-made)
- [API reference](#api-reference)
- [Authentication](#authentication)
- [Tests](#tests)
- [Evaluation](#evaluation)
- [Deploying (Render)](#deploying-render)
- [Project layout](#project-layout)
- [Troubleshooting](#troubleshooting)

## Quick start

Once AWS Cognito is set up ([details](#4-aws-cognito-one-time)):

```bash
python3 -m venv venv
venv/bin/python -m pip install -r requirements-admin.txt   # includes requirements.txt
cp .env.example .env                                        # fill in OpenRouter + Cognito values
AWS_PROFILE=<admin-profile> venv/bin/python scripts/provision_drivers.py
AWS_PROFILE=<admin-profile> venv/bin/python scripts/provision_coordinator.py --email you@example.com --name "Ops Lead"
venv/bin/python -m uvicorn app.main:app --reload
```

Then open <http://127.0.0.1:8000/> and pick a tab:
- **Driver:** e.g. `9000010001` with the driver password. You land in the chat (`/driver.html`).
- **Coordinator:** the email you provisioned. You land in the console (`/ops.html`).

## Architecture

```
index.html: about the app + sign-in card [ Driver | Coordinator ]
   │ mobile + password                            │ email + password
   ▼                                              ▼
POST /auth/login ──► Amazon Cognito InitiateAuth (server-side, SECRET_HASH)
   │ ◄── ID + refresh tokens as httpOnly cookies
   ▼                                              ▼
POST /chat                                     /ops/*
   │ current_driver(): verify JWT → custom:driver_id    current_coordinator(): group "coordinators"
   ▼                                              │
app/agent.py                                      │
  before LLM  safety / "talk to a human" → fixed reply + escalate (LLM not called)
              language detection · intent · PII redaction · model routing
  LLM loop    OpenRouter tool calls, token budget, retries
  after LLM   escalate on 3 tool failures / CRITICAL load with no slot
   │                                              │
   ▼                                              │
app/tools_schema.py  ownership check: a shipment/hold must belong to this driver
   │                                              │
   ▼                                              ▼
app/scheduler.py   rank slots · at-risk detection · facility plan · priority swaps
app/service.py     booking / ETA / holds (BEGIN IMMEDIATE transactions, unique indexes)
app/ops.py         proactive messages · swap approval · driver exceptions
   │
   ▼
SQLite: data/setuhaul_freight_operations.db (migrations applied at startup)
```

## Setup

### Prerequisites

- Python 3.13+ (developed on 3.14)
- An [OpenRouter](https://openrouter.ai/) API key
- An AWS account (Cognito) and an admin AWS CLI profile for the one-time
  account provisioning
- The demo seed `data/setuhaul_seed.db` is committed. It's synthetic data
  for **one day, 2026-08-04**: 2 facilities (Jaipur, Gurugram), 9 docks,
  106 slots, 15 drivers and 21 shipments.

### 1. Virtualenv

`venv/` isn't committed; create it locally.

```bash
python3 -m venv venv
venv/bin/python -m pip install --upgrade pip
venv/bin/python -m pip install -r requirements.txt         # to run the app
venv/bin/python -m pip install -r requirements-admin.txt   # + boto3, for the provisioning scripts
```

> Commands here call `venv/bin/python -m <tool>` explicitly, so they work
> even if your shell has another venv activated. If you copy the project
> folder, rebuild the venv (see [Troubleshooting](#troubleshooting)).

### 2. `.env`

```bash
cp .env.example .env
```

| Variable | Required | Default / example |
|---|---|---|
| `OPENROUTER_API_KEY` | yes | `sk-or-v1-…` |
| `OPENROUTER_BASE_URL` | no | `https://openrouter.ai/api/v1` |
| `OPENROUTER_MODEL` | no | a tool-calling model, e.g. `anthropic/claude-sonnet-4.5` |
| `OPENROUTER_MODEL_FAST` | no | cheaper model for pure small talk ("thanks", "ok"); unset means always `OPENROUTER_MODEL` |
| `COGNITO_REGION` | yes | `ap-southeast-2` |
| `COGNITO_USER_POOL_ID` | yes | `ap-southeast-2_XXXXXXXXX` |
| `COGNITO_CLIENT_ID` | yes | from the app client |
| `COGNITO_CLIENT_SECRET` | yes | from the app client ("Show client secret") |
| `COORDINATOR_GROUP` | no | `coordinators` |
| `DEFAULT_COUNTRY_CODE` | no | `+91`, prefixed to a bare 10-digit number |
| `LLM_MAX_TOKENS` / `TURN_TOKEN_BUDGET` | no | `700` per completion / `40000` per driver turn |
| `LLM_MAX_RETRIES` / `LLM_TIMEOUT_S` | no | `3` (exponential backoff) / `60` |
| `RATE_LOGIN_PER_IP` / `RATE_LOGIN_PER_USER` / `RATE_CHAT_PER_DRIVER` | no | `10/300`, `5/300`, `20/60` (requests/seconds) |
| `MAX_MESSAGE_CHARS` | no | `2000` |
| `SETUHAUL_DB_PATH` | no | override the SQLite file (tests and evals use this) |

`.env` is gitignored. Never commit it.

### 3. Database and migrations

Nothing to run. There are two files:

| File | Git | Role |
|---|---|---|
| `data/setuhaul_seed.db` | committed | Pristine demo data. Never written to. Tests and evals copy it. |
| `data/setuhaul_freight_operations.db` | **ignored** | The working DB the app writes (chats, bookings, swaps). Created from the seed on first start. |

At startup the app creates the working DB if it's missing, then applies
any pending `data/migration_*.sql`. Migrations are recorded in
`schema_migrations`, so each runs exactly once.

To reset the demo, run `venv/bin/python scripts/reset_db.py`. It backs
up the working DB to `data/*.bak.db`, copies the seed over it, and needs
a server restart.

| Migration | Adds |
|---|---|
| `001_holds_and_idempotency` | `slot_holds`, `idempotency_keys` |
| `002_language_proposals_notifications` | `chat_threads.preferred_language`, `appointments.continuation_slot_id` (two-slot unloads), `reschedule_proposals` (priority swaps), `proactive_notifications` |

### 4. AWS Cognito (one time)

Click-by-click steps are in [PLAN.md](PLAN.md) under "AWS Setup Guide". In short:

1. **Create a user pool:** Traditional web application, sign-in with
   **Phone number** (plus Email for coordinators), **self-registration off**.
2. **Add a custom attribute:** `driver_id` (String).
3. **Configure the app client:**
   - Enable **`ALLOW_USER_PASSWORD_AUTH`** and `ALLOW_REFRESH_TOKEN_AUTH`.
   - Untick **Write** for `custom:driver_id`.
   - Copy the client ID and secret into `.env`.

### 5. Provision accounts (one time, admin AWS profile)

The running app needs **no** AWS credentials; only these scripts do.

```bash
aws login --profile <admin-profile>     # if the session expired

# Drivers: one Cognito user per row in `drivers`, username = phone, custom:driver_id set
AWS_PROFILE=<admin-profile> venv/bin/python scripts/provision_drivers.py --dry-run
AWS_PROFILE=<admin-profile> venv/bin/python scripts/provision_drivers.py

# Coordinator: creates the "coordinators" group if missing and adds the user
AWS_PROFILE=<admin-profile> venv/bin/python scripts/provision_coordinator.py \
  --email ops@example.com --name "Ops Lead"
```

- **Passwords:** prompted for with the input hidden, or set
  `DEMO_DRIVER_PASSWORD` / `COORDINATOR_PASSWORD`. The pool policy needs
  8+ characters with an uppercase letter, a lowercase letter, a number
  and a symbol.
- **No messages are sent:** no SMS or email.
- **Safe to re-run:** existing users are skipped. Use `--only DRV001`
  and `--reset-password` as needed.

## Running and demo walkthrough

```bash
venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
curl http://127.0.0.1:8000/health      # {"status":"ok"}
```

### Demo accounts

Every driver signs in with `90000100NN`: type the 10 digits, and the
`+91` is added for you. They all use the password set during
provisioning.

| Mobile | Driver | Notes from the seed data |
|---|---|---|
| 9000010001 | DRV001 Rajesh Kumar | SHP1017 (LOW) is 45 min late for its 12:00 slot |
| 9000010003 | DRV003 Mukesh Yadav | arrived early; has a second load (SHP1018) |
| 9000010005 | DRV005 Gurpreet Singh | SHP1005 (HIGH): the booked dock D3 broke down |
| 9000010006 | DRV006 Manoj Sharma | SHP1006 (HIGH) is 80 min late; next load is in Gurugram at 14:00 |
| 9000010007 | DRV007 Nitin Patil | two loads, incl. SHP1016 (31 t, needs the HEAVY dock) |
| 9000010014 | DRV014 Pradeep Jat | SHP1014 (CRITICAL) |
| 9000010015 | DRV015 Mohammed Salim | SHP1015 (reefer): the reefer dock is in maintenance; no slot left today |

The other drivers are DRV002, 004 and 008–013, all on the same
`90000100NN` pattern.

### Sign-in page (`/`)

The left side explains the product: what it does, how it works, and the
numbers behind the problem. The card on the right has two tabs:
- **Driver:** mobile number with `+91`, plus password.
- **Coordinator:** work email plus password.

Each role is sent to its own page after signing in. First-time temporary
passwords are changed here for both roles. Already signed in? `/`
forwards you to your page. `/?role=coordinator` opens the Coordinator
tab directly.

### Driver chat (`/driver.html`)

- Sign in, then write in any language: *"Tire damage near Neemrana, 90
  minutes late"*, *"bhai gaadi kharab ho gayi, 2 ghante late"*, or
  *"நான் 1 மணி நேரம் தாமதமாக வருவேன்"*.
- The bot greets you with your real shipment, vehicle and ETA. It records
  the new ETA, offers the best 2–3 slots and books one when you confirm.
- **Language** is detected per message and kept for the thread, so "ok"
  or "11:30" keep it. Supported: English, Hindi, Hinglish, Marathi,
  Bengali, Punjabi, Gujarati, Odia, Tamil, Telugu, Kannada and Malayalam.
- **Safety:** a message like *"truck ka accident ho gaya"* gets an
  immediate fixed reply ("call 112…") and goes to a coordinator. The LLM
  isn't involved.
- **Proactive messages** from operations (slot at risk, swap approved)
  appear in the chat within about 15 seconds.

### Coordinator console (`/ops.html`)

| Tab | What it does |
|---|---|
| **At risk** | Appointments that will be missed: a late ETA, the booked dock down, or no-show risk at the **As of** time. Each card shows the scheduler's 3 best slots with **Book**, plus **Message driver** (once per appointment, in the driver's language) and, for HIGH/CRITICAL loads, **Look for a priority swap**. |
| **Facility plan** | Re-plans every truck at a facility that has no appointment or an at-risk one (priority first, then ETA) and compares it with first-come-first-served. Nothing is booked until you click **Book**. |
| **Swap approvals** | An urgent truck takes our own lower-priority truck's slot, and that truck gets its next-best slot. **Approve** moves both in one transaction and messages both drivers. |
| **Escalations** | Conversations handed to a human, with the reason and the driver's last message. |
| **Driver reports** | Delays and breakdowns drivers reported, by severity. |

The KPI cards at the top (At risk, Swaps to approve, Escalations, Driver
reports) double as shortcuts to their tabs. Booking and approving ask for
confirmation in a dialog.

**Try this:** set **As of** to `2026-08-04 10:45`, open **At risk**,
and click **Message driver** on SHP1006. Then sign out, sign in on `/`
as driver `9000010006`, and you'll see the message.

### Look and feel

`app/static/theme.css` is the shared theme: navy for actions, saffron
for brand highlights. Light and dark mode follow the OS. All three pages
work at phone width; on a phone the sign-in card comes first. Shared
helpers (session check, safe DOM building, toasts) live in
`app/static/common.js`. Every piece of server data is inserted as text,
never as HTML.

## How decisions are made

### Slot ranking (`app/scheduler.py`)

**A slot is excluded when any of these is true:**
- it's outside facility hours or after `LAST_NEW_START_TIME`;
- the dock type is wrong, it lacks refrigeration, or its weight limit is
  too low (loads over `HEAVY_DOCK_REQUIRED_KG` need the HEAVY dock);
- the dock is not ACTIVE, or has a breakdown or maintenance event during
  the slot;
- it's occupied or held by someone else;
- it starts before the truck's ETA plus 10 minutes;
- the unload would finish after the driver's "must finish by" time.

**Long unloads take two slots.** If the unload is longer than one slot
(e.g. 75 minutes in 60-minute slots), it uses the back-to-back slot on the
same dock. The second slot is blocked as an extension and released again
on reschedule.

**Score (lower is better):**
- the minutes of waiting after the ETA, plus
- **45** for putting a standard load on a reefer or heavy dock, plus
- **240** if the unload would make the driver late (with a 60-minute
  turnaround) for their next shipment, plus
- **5** for using two slots.

### At-risk detection

| Code | Rule |
|---|---|
| `LATE_ETA` | ETA is after slot start + the facility's `NO_SHOW_GRACE_MIN`, and the truck hasn't gated in |
| `DOCK_DOWN` | the booked dock has a breakdown or maintenance event during the slot |
| `NO_SHOW_RISK` | the **As of** time is past slot start + grace, and the truck hasn't gated in |

### Facility plan and priority swaps

- **Plan:** trucks are taken in order of priority (CRITICAL → LOW) and
  then ETA. Each gets its best-scored slot, and no slot is used twice. The
  baseline is first-come-first-served: ETA order, earliest feasible slot.
- **Swap:** offered only for HIGH or CRITICAL loads, when all of these
  hold:
  - a strictly lower-priority SetuHaul truck holds an earlier slot;
  - that truck isn't at the gate yet and not mid-unload;
  - the swap saves at least 30 minutes;
  - the displaced truck still gets a slot within 180 minutes of its own.
- The agent can only **propose** a swap. A coordinator approves it.

### Escalation (`app/policy.py`, `app/agent.py`)

| Trigger | Handling |
|---|---|
| Safety words (accident, injury, fire, theft…, in English, Hinglish, Hindi and South Indian languages) | fixed reply + escalate; the LLM isn't called |
| An explicit request for a human ("talk to a coordinator", "kisi se baat karao") | fixed reply + escalate; the LLM isn't called |
| 3 tool failures in one turn | escalate |
| A CRITICAL load with no feasible slot | escalate |
| Token budget or tool-iteration limit exceeded | escalate |
| No feasible slot after a wider search, or data contradicts the driver | the LLM calls `escalate` (prompt rule) |

### Guardrails

- **Identity:** the driver comes only from the verified token, never from
  the request.
- **Ownership:** every tool call is checked. Another driver's
  `shipment_id` or `hold_id` returns `Forbidden`.
- **Booking:** the service validates dock compatibility itself instead of
  trusting the LLM, and the prompt requires the driver's explicit
  confirmation before booking.
- **PII:** phone, email, licence and ID numbers are removed from driver
  text before it reaches the LLM. Logs also redact vehicle registrations.

## API reference

| Method & path | Auth | Purpose |
|---|---|---|
| `POST /auth/login` | none | `{phone, password}`; `phone` may be a coordinator's email. Sets cookies and returns `{role, driver_id, driver_name}` or `{role: "coordinator", name, username}`, or `{challenge: "NEW_PASSWORD_REQUIRED", session, phone}` |
| `POST /auth/new-password` | none | `{phone, session, new_password}`: completes the challenge and signs in |
| `GET /auth/session` | cookie (optional) | always 200: `{authenticated, role?, …}`. Refreshes an expired token server-side. |
| `POST /auth/refresh` | refresh cookie | issue a new ID token |
| `POST /auth/logout` | cookie | revoke the refresh token, clear the cookies |
| `GET /auth/me` | driver | `{role, driver_id, driver_name}` |
| `POST /chat` | driver | `{message}` → `{thread_id, reply, escalated}` |
| `GET /chat/history` | driver | the driver's latest thread and its messages |
| `GET /ops/facilities` | coordinator | active facilities |
| `GET /ops/at-risk?facility_id=&as_of=` | coordinator | at-risk appointments with the top 3 suggestions and `driver_notified` |
| `GET /ops/shipments/{id}/suggestions?after_ts=&not_after_ts=` | coordinator | ranked slots for one shipment |
| `GET /ops/facilities/{id}/plan` | coordinator | `{plan, baseline}`, each with assignments, unassigned and metrics |
| `POST /ops/book` | coordinator | `{shipment_id, slot_id}`, booking source `SCHEDULING_TOOL` |
| `POST /ops/shipments/{id}/notify` | coordinator | proactive at-risk message to the driver (once per appointment) |
| `POST /ops/shipments/{id}/swap-proposal` | coordinator | create a priority-swap proposal |
| `GET /ops/proposals?status=PENDING\|ALL` | coordinator | swap proposals |
| `POST /ops/proposals/{id}/approve` · `/reject` | coordinator | `{note}`; approval moves both trucks in one transaction |
| `GET /ops/escalations` · `GET /ops/exceptions` | coordinator | escalated threads · driver-reported exceptions |
| `GET /health` | none | liveness check |

- **Auth:** "driver" or "coordinator" means the `sh_id` httpOnly cookie
  from `/auth/login`, or an `Authorization: Bearer <Cognito ID token>`
  header. The token needs `custom:driver_id` (driver) or `coordinators`
  in `cognito:groups` (coordinator).
- **Errors:**
  - `401` not signed in
  - `403` wrong role
  - `409` booking conflict or incompatible slot (coordinator routes)
  - `422` message over 2,000 characters
  - `429` rate limited, with a `Retry-After` header

```bash
curl -c jar -X POST http://127.0.0.1:8000/auth/login -H "Content-Type: application/json" \
  -d '{"phone": "9000010003", "password": "<password>"}'
curl -b jar -X POST http://127.0.0.1:8000/chat -H "Content-Type: application/json" \
  -d '{"message": "I am running late, whats going on with my shipment?"}'
```

## Authentication

- **Login:** `POST /auth/login` calls Cognito `InitiateAuth`
  (`USER_PASSWORD_AUTH`) from the server with
  `SECRET_HASH = Base64(HMAC-SHA256(client_secret, username + client_id))`.
  The client secret never reaches the browser.
- **Cookies:** tokens are kept in **httpOnly, SameSite=Strict** cookies,
  marked `Secure` over HTTPS. The refresh cookie is scoped to `/auth`. A
  refresh uses the user's `sub` for `SECRET_HASH`.
- **Verification:** each request checks the ID token locally against the
  pool's JWKS: RS256 signature, issuer, audience (our client ID), expiry
  and `token_use == "id"`. The keys are fetched with certifi's CA bundle.
  Drivers must exist in `drivers` and not be `SUSPENDED` or `INACTIVE`.
- **No account probing:** a wrong password and an unknown number give the
  same message. Login is rate-limited per IP and per number.
- **Why no Redis:** chat history lives in SQLite (`chat_threads`,
  `chat_messages`), keyed by the verified driver. A separate Redis
  session-to-customer map would add nothing.

## Tests

```bash
venv/bin/python -m pytest -q        # 95 tests, no network, no tokens
```

Each test gets a private copy of the seed database, with migrations
applied. Auth tests sign tokens with a locally generated RSA key. Agent
tests use a scripted fake LLM.

| File | Covers |
|---|---|
| `test_scheduler.py` | ranking, dock/reefer/heavy rules, breakdowns, two-slot unloads, next-load conflicts, at-risk, plans without double-booking, booking validation, swap propose/approve/reject, proactive notifications |
| `test_agent.py` | safety handled without the LLM, language injected and sticky, PII not sent, refused shipments, failure escalation, exception logging, model routing |
| `test_lang_policy_pii.py` | 12 languages, ambiguous messages, triggers, intent, routing, redaction |
| `test_auth.py` | token verification cases, phone normalisation, login cookies, `/auth/session`, cross-driver refusal |
| `test_ops_api.py` | coordinator role checks, at-risk/notify/plan/book, swap approval, login rate limit, message size |
| `test_concurrency.py` | many simultaneous bookings for one slot: exactly one wins |

## Evaluation

```bash
venv/bin/python evals/scheduler_eval.py --scenarios 200                      # plan vs first-come-first-served
venv/bin/python evals/scheduler_eval.py --scenarios 200 --capacity-cut 0.6   # a tight day
venv/bin/python evals/run_agent_eval.py                                      # 30 scenarios, offline (free)
venv/bin/python evals/run_agent_eval.py --live                               # real LLM (costs tokens)
```

Both evals run on temporary copies of the seed database. The agent eval
(`evals/driver_messages.jsonl`) covers:
- delays in 9 languages
- early arrival, several shipments, and a next-pickup constraint
- safety, theft and requests for a human
- prompt injection aimed at another driver's shipment
- PII in a message

Scheduler results, 100 scenarios at Jaipur with about 8 delayed trucks
each:

| Capacity | Plan beats FCFS (priority-weighted wait) | Avg CRITICAL+HIGH wait, plan vs FCFS | Plan worse |
|---|---|---|---|
| seed day | 9% of scenarios | 50.4 vs 52.1 min | 0% |
| 40% of free slots removed | 38% | 74.6 vs 81.1 min | 2% |
| 60% removed | 51% | 101.7 vs 115.0 min | 4% |

Priority ordering only pays off when trucks compete for slots. The greedy
plan isn't optimal; CP-SAT is a possible next step.

## Deploying (Render)

`render.yaml` defines a free web service.

1. In the [Render dashboard](https://dashboard.render.com/), choose
   **New + → Blueprint** and point it at this repo.
2. Fill in the `sync: false` secrets: `OPENROUTER_API_KEY`,
   `COGNITO_USER_POOL_ID`, `COGNITO_CLIENT_ID` and `COGNITO_CLIENT_SECRET`.
3. Deploy. Render runs `pip install -r requirements.txt`, then
   `uvicorn app.main:app --host 0.0.0.0 --port $PORT`. Migrations run at
   startup.

**Free-tier caveats:**
- The instance sleeps after about 15 minutes idle.
- The disk is ephemeral. The working DB is re-created from
  `setuhaul_seed.db` on each fresh start. For durable bookings, use a
  persistent volume or Postgres.
- The rate limiter is in-memory per process. Put Cloudflare or an API
  gateway in front for real traffic.

## Project layout

```
app/
  main.py            FastAPI app: /auth/*, /chat, /ops/*, /health; migrations at startup; serves static/
  auth.py            Cognito sign-in, JWKS verification, current_driver / current_coordinator
  agent.py           Conversation loop: pre/post-LLM policy, language, PII, routing, token budget
  tools_schema.py    LLM tool schemas, per-driver ownership check, dispatcher
  scheduler.py       Slot ranking, at-risk, facility plan, FCFS baseline, priority swaps
  service.py         Booking / ETA / holds, booking validation, two-slot unloads
  ops.py             Proactive messages, swap approval, driver exceptions, console queries
  lang.py            Deterministic language detection
  policy.py          Escalation triggers, fixed safety replies, intent, model routing
  pii.py             PII redaction
  obs.py             Structured JSON log line per agent turn
  ratelimit.py       Sliding-window rate limiter
  migrations.py      Applies data/migration_*.sql once each
  db.py, config.py, errors.py, ids.py
  static/index.html  Landing page: about the app + Driver/Coordinator sign-in
  static/driver.html Driver chat
  static/ops.html    Coordinator console
  static/theme.css   Shared theme (light/dark)
  static/common.js   Shared helpers: session, safe DOM, toasts
data/
  setuhaul_seed.db   Pristine demo data (committed, read-only)
  setuhaul_freight_operations.db  Working DB (gitignored, created from the seed)
  migration_*.sql    Applied at startup, once each
scripts/             provision_drivers.py, provision_coordinator.py (admin AWS profile), reset_db.py
evals/               scheduler_eval.py, run_agent_eval.py, driver_messages.jsonl
tests/               95 tests (pytest)
somifde/             Scratch notebook, not used by the app
.env.example         Template for .env
requirements.txt     Runtime dependencies
requirements-admin.txt  + boto3 / botocore[crt] for the scripts
render.yaml          Render Blueprint
PLAN.md              Implementation plan, status and the AWS setup guide
TODO.md              Backlog with done/open status
```

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `ModuleNotFoundError: No module named 'jwt'`, with a traceback through another project's `venv/` | The venv was copied from another folder, so its scripts still point there | `python3 -m venv --clear venv`, reinstall the requirements, open a new terminal; in VS Code, **Python: Select Interpreter** → `./venv/bin/python`. Check with `which uvicorn`. |
| `pip install` succeeds but the package is still missing | Same stale venv | `venv/bin/python -m pip install …` |
| "Invalid session" right after a correct password | JWKS fetch failed (`CERTIFICATE_VERIFY_FAILED`) | Handled via certifi; make sure `certifi` is installed |
| "Login is not configured on the server" | `COGNITO_*` missing | Fill in `.env` and restart |
| "Incorrect mobile number or password" every time | Wrong password, or the user isn't provisioned | `provision_drivers.py --only DRVxxx --reset-password` |
| Cognito says `USER_PASSWORD_AUTH` isn't enabled | App client flow is off | Enable `ALLOW_USER_PASSWORD_AUTH` |
| "Too many requests" / `429` | Rate limit hit (5 login attempts per number per 5 min) | Wait, or restart the server (the limits are in-memory) |
| `/ops.html` says "not a coordinator" | User isn't in the `coordinators` group | Run `provision_coordinator.py --email …` |
| The **At risk** tab looks empty or small | The seed day is 2026-08-04 | Set **As of** to a time on that day to include no-show risk |
| `MissingDependencyException: botocore[crt]` | `aws login` credentials need the CRT extra | `venv/bin/python -m pip install -r requirements-admin.txt` |
| Chat returns a 500 | `OPENROUTER_API_KEY` missing or invalid | Set a valid key in `.env` |
| Demo data looks "used" (trucks already rebooked, old chats) | The working DB keeps everything you did | `venv/bin/python scripts/reset_db.py`, then restart |
| `/driver.html` or `/ops.html` sends you back to `/` | Not signed in, or signed in with the other role | Sign in on `/` with the right tab |
