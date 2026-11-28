# Implementation Plan: SetuHaul Driver Agent

Working plan derived from [TODO.md](TODO.md). We go phase by phase. Each phase ends
with tests passing and a commit.

## Status (2026-11-28)

| Phase | Status |
|---|---|
| 0. Secret hygiene | ✅ done |
| 1. Cognito login | ✅ done, plus a coordinator role (Cognito group `coordinators`) |
| 2. Language detection | ✅ done (`app/lang.py`, 12 languages, sticky per thread) |
| 3. Scheduling engine | ✅ done (`app/scheduler.py`: ranking, at-risk, facility plan, FCFS baseline, swaps), plus the coordinator console `/ops.html`. CP-SAT is still optional. |
| 4. Production layers | ✅ rate limits, PII redaction, retries, token budget, model routing, structured logs. Open: Cloudflare/API gateway, OpenTelemetry export, Postgres with row-level security. |
| 5. Evaluation | ✅ `evals/` (scheduler vs FCFS; 30 agent scenarios, offline and live). Open: run the full `--live` eval before submission. |

What changed from the original plan:
- `GET /ops/reschedule-suggestions` became the `/ops/*` API plus a console.
- Long unloads now book two back-to-back slots. This needed migration 002, because
  75–90-minute unloads couldn't be rebooked into 60-minute slots at all.
- Booking now validates dock compatibility.

The table below is the **original** assessment, kept for reference.

## Where the code stood at the start

| Area | Current state | Gap |
|---|---|---|
| API | FastAPI: `/chat`, `/chat/history/{driver_id}`, `/health`, static UI | No auth. The caller picks any `driver_id`. |
| Identity | UI asks "type your driver ID" and keeps it in `localStorage` | Anyone can act as any driver. |
| Tool authz | `call_tool` takes `shipment_id` from LLM arguments | Not checked against the logged-in driver, so the LLM can read or book other drivers' shipments. |
| History | SQLite `chat_threads` / `chat_messages`, keyed by driver | Works. Redis isn't needed for this. |
| Scheduling | `list_feasible_slots` does SQL filtering and sorts by earliest slot | No scoring, no multi-truck optimisation, no priority handling. |
| Language | The LLM asks the driver for their language in its first message | The brief asks for deterministic detection. |
| Rate limit / PII / evals | None | All still to build. |
| Secrets | A real `.env` is committed and pushed, and there's no `.gitignore` | Rotate the key and untrack the file. |

---

## Phase 0: Secret hygiene (do first, about 10 min)
1. Rotate the OpenRouter key at openrouter.ai, then put the new key in your local `.env`.
2. Add a `.gitignore` covering `.env`, `venv/`, `__pycache__/`, `.DS_Store`, `dist/` and `.pytest_cache/`.
3. Run `git rm --cached .env` and add `.env.example` with placeholders (the README already refers to it).
4. Commit.

## Phase 1: Login with Amazon Cognito (this session)

### Design decisions (FDE reasoning)
- **Drivers are provisioned by ops, with no public sign-up.** If anyone could register and
  claim `driver_id=DRV001`, auth would be cosmetic. Ops creates a Cognito user per driver
  and stamps it with an immutable `custom:driver_id`. This differs from the class demo,
  which enabled self-registration.
- **Phone number + password sign-in.** Drivers already have unique phones in
  `drivers.phone`. Usernames are E.164 numbers, e.g. `+919000010001`. OTP over SMS can
  come later, because it needs SNS production access and costs money.
- **The backend proxies Cognito, and the client secret never reaches the browser.**
  FastAPI calls `InitiateAuth` (`USER_PASSWORD_AUTH`) with a `SECRET_HASH`, which is the
  same HMAC the instructor showed.
- **Tokens go in httpOnly cookies, not `localStorage`,** so an XSS bug can't steal them.
- **The backend verifies the ID token locally against Cognito's public JWKS.** It checks
  the signature, `iss`, `aud` (client ID), `exp` and `token_use == "id"`, then reads
  `custom:driver_id`. No AWS credentials are needed at runtime, so Render only needs four
  env vars.
- **No Redis.** Chat history already lives in SQLite keyed by `driver_id`, and once
  `driver_id` comes from a verified token, the session-to-customer mapping the instructor
  stored in Redis is redundant. *(If the course grades Redis use, we can add it in
  Phase 1b as a history cache. Your call.)*

### Code changes
| File | Change |
|---|---|
| `requirements.txt` | Add `PyJWT[crypto]`, `boto3`. |
| `app/config.py` | Add `COGNITO_REGION`, `COGNITO_USER_POOL_ID`, `COGNITO_CLIENT_ID`, `COGNITO_CLIENT_SECRET`. |
| `app/auth.py` (new) | `secret_hash()`; `cognito_login()`, `cognito_new_password()`, `cognito_refresh()`; `verify_id_token()` with a cached JWKS; a FastAPI dependency `current_driver()` that also checks the driver exists and is `ACTIVE`. |
| `app/main.py` | `POST /auth/login`, `POST /auth/new-password`, `POST /auth/refresh`, `POST /auth/logout`, `GET /auth/me`. `/chat` drops `driver_id` from the body and uses `current_driver`. `/chat/history/{driver_id}` becomes `GET /chat/history` for the logged-in driver. |
| `app/tools_schema.py` | **Ownership gate**: any tool argument with a `shipment_id` must belong to the logged-in driver (reuse `resolve_shipment_for_driver`), otherwise return `{"error": "Forbidden"}`. Check `hold_id` ownership the same way. |
| `app/static/index.html` | Replace the driver-ID gate with a login form (phone + password, plus a set-new-password step on first login). Send `credentials: 'same-origin'`. Add a logout button. On a 401, refresh once, then show the login form. |
| `scripts/provision_drivers.py` (new) | One-off admin script: for each row in `drivers`, run `AdminCreateUser` (phone, `custom:driver_id`, phone marked verified, message suppressed) and `AdminSetUserPassword` with a demo password. Runs with an **admin** AWS profile. |
| `tests/test_auth.py` (new) | Sign tokens with a locally generated RSA key and monkeypatched JWKS. Cover valid token, expired token, wrong audience, access token used instead of ID token, missing `driver_id`, and a cross-driver `shipment_id` being refused. |
| `render.yaml`, `README.md` | Add the four Cognito env vars (`sync: false` for the secret) and a login section. Remove the "no authentication" caveat. |

### Known Cognito gotchas we will handle
- The app client must have **ALLOW_USER_PASSWORD_AUTH** enabled. This is what broke the live class demo.
- `SECRET_HASH` for `REFRESH_TOKEN_AUTH` must be computed with the user's **`sub`**, not the phone alias.
- Custom attributes appear in the **ID token**, not the access token.
- Remove **write** permission on `custom:driver_id` for the app client, so users can't change their own driver ID.

## Phase 2: Deterministic language detection
- Add `app/lang.py` with `detect_language(text)`. It uses Unicode script ranges for
  Devanagari, Tamil, Telugu, Kannada, Malayalam, Bengali and Gurmukhi, a small
  romanised-Hindi keyword list ("hai", "nahi", "kitna", "gaadi"…) and an English fallback.
- `agent.py` detects the language for each message and injects
  `Reply in: <language>` into the system prompt. Drop the LLM's language question in its
  first message, so it goes straight to the shipment summary.
- Store the detected language on the thread, using a new column added in a migration.
- Unit tests with a table of real driver-style messages.

## Phase 3: Scheduling engine
- Add `app/scheduler.py`: score each feasible slot by
  `wait_after_eta + penalty(dock_type_mismatch) + penalty(priority) + penalty(conflicts with driver's next pickup)`.
  Return the top N with the reason for each score.
- Batch mode: when several delayed trucks target one facility, run a greedy assignment
  ordered by priority and then by ETA. Optionally use OR-Tools CP-SAT later.
- Priority swap: if an URGENT shipment's best slot is held by our own lower-priority
  truck, propose a swap that a coordinator must approve. This is human-in-the-loop and
  goes through the `escalate` path with a structured payload.
- Expose the same engine to coordinators through `GET /ops/reschedule-suggestions`.
  This is "manual first, agentic second".

## Phase 4: Production layers
- Rate limiting: `/auth/login` limited per IP (against brute force), `/chat` limited per
  driver (against token burn). Use in-memory limits for the demo, and Cloudflare or an API
  gateway in front later.
- PII: redact phone numbers, licence numbers and registrations from logs and from
  anything sent to the LLM that it doesn't need.
- Model routing: a cheap model for small talk and status checks, a strong model for
  rescheduling turns.
- Observability: structured logs per turn (driver, tools called, latency, tokens). Add
  OpenTelemetry later.

## Phase 5: Evaluation
- `evals/driver_messages.jsonl` holds about 40 scenarios (delay, breakdown, early
  arrival, multi-shipment, Hindi/Tamil, prompt-injection attempts at another driver's
  shipment), each with the tool calls and outcome we expect.
- A runner script reports the pass rate and scheduling metrics (minutes of wait saved,
  escalation rate).

---

# AWS Setup Guide: Cognito login

Region: **ap-southeast-2 (Sydney)**, to match your existing `kiosk` profile. Use any
region you like, but keep it consistent.

## Step 1: Create the user pool (console)
1. Sign in to the AWS console with your **admin/root** login, not `kisko_user_2`.
   Search for **Cognito** and choose **Create user pool**.
2. Application type: **Traditional web application**. Name it `setuhaul-driver-app`.
3. Options for sign-in identifiers: tick **Phone number**. Optionally also tick **Email**
   for your own testing.
4. **Self-registration: leave this unticked.** Ops provisions drivers.
5. Required attributes for sign-up: none. Return URL: leave blank, because we don't use
   the hosted UI.
6. Choose **Create user directory**.

## Step 2: Add the `driver_id` custom attribute
1. Open the pool, go to **Authentication → Sign-up → Custom attributes**, and choose **Add custom attributes**.
2. Name `driver_id`, type String, max length 16, **Mutable: unticked**. Save.
   Cognito stores it as `custom:driver_id`.

## Step 3: Configure the app client
1. Open the pool, go to **Applications → App clients**, and select the client that was created.
2. **Edit** the authentication flows and enable:
   - ✅ **Sign in with username and password: ALLOW_USER_PASSWORD_AUTH**
   - ✅ **Get new user tokens from existing authenticated sessions: ALLOW_REFRESH_TOKEN_AUTH**
3. Token expiration: ID/access tokens 60 min, refresh token 30 days. These are the defaults and are fine.
4. **Attribute permissions**: edit them. Under *Write*, **untick `custom:driver_id`**.
   Leave it ticked under *Read*.
5. Copy the **Client ID** and **Client secret** (choose "Show client secret").

## Step 4: Collect the values for `.env`
From the pool's **Overview** page, copy the **User pool ID** (it looks like
`ap-southeast-2_AbC123xyz`). Then add these lines to `.env`:

```
COGNITO_REGION=ap-southeast-2
COGNITO_USER_POOL_ID=ap-southeast-2_XXXXXXXXX
COGNITO_CLIENT_ID=xxxxxxxxxxxxxxxxxxxxxxxxxx
COGNITO_CLIENT_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

(`.env` will be gitignored after Phase 0. Never commit these.)

## Step 5: Permissions for provisioning drivers
The running app needs **no** AWS credentials. Only the one-off provisioning script does.
Pick one of these:
- **Option A (simplest):** run the script with your admin profile:
  `aws login --profile Rahul`, then `AWS_PROFILE=Rahul python scripts/provision_drivers.py`.
- **Option B (least privilege):** attach this inline policy to `kisko_user_2` and use `kiosk`:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": [
      "cognito-idp:AdminCreateUser",
      "cognito-idp:AdminSetUserPassword",
      "cognito-idp:AdminGetUser",
      "cognito-idp:AdminDeleteUser",
      "cognito-idp:ListUsers"
    ],
    "Resource": "arn:aws:cognito-idp:ap-southeast-2:<ACCOUNT_ID>:userpool/<USER_POOL_ID>"
  }]
}
```

## Step 6: Smoke test (after Phase 1 code lands)
1. Run `python scripts/provision_drivers.py`. It creates 15 drivers, for example
   `+919000010001` → `DRV001`.
2. Run `uvicorn app.main:app --reload`, open http://127.0.0.1:8000, and log in as
   `+919000010001` with the demo password.
3. Check that the chat greets **Rajesh Kumar** without you typing a driver ID.
4. Negative tests: a wrong password gives 401; a tampered cookie gives 401; asking the
   bot about another driver's shipment ID gets refused.
