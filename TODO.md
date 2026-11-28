# TODO — SetuHaul Logistics Agent

Source: class session recordings in `Audio/` (`vtt1.rtf`, `vtt2.rtf`, the same
session; vtt2 has speaker names). The session covered (1) user auth with Amazon
Cognito and (2) the brief for Project 2, the SetuHaul driver-exception agent.
Each item notes what the repo already has, where that's relevant.

## 0. Urgent: security
- [ ] **Rotate the OpenRouter API key.** `.env` holding a real key is committed
      (commit `f0c3745`) and pushed to `origin/main` on GitHub. Treat the key as leaked.
- [ ] Add a `.gitignore` (`.env`, `venv/`, `__pycache__/`, `.DS_Store`, `dist/`) and run
      `git rm --cached .env`. Add a `.env.example` with placeholders, which the README
      already refers to.
- [ ] Optional: remove `.env` from git history (`git filter-repo`), then force-push.

## 1. Understand the problem (FDE discovery)
- [ ] Read the project document and ER diagram the team will share, then map them to
      the tables in `data/setuhaul_freight_operations.db`.
- [ ] Write down the baseline numbers for the case:
      - 280–360 loads a day
      - 6 destination facilities with 32 dock doors in total
      - 190–240 receiving appointments a day across all carriers
      - 15–25 driver exception messages a day
      - 5 ops coordinators per shift
- [ ] Map the journey: shipment planned → driver/truck assigned → appointment booked →
      travel → gate/yard → dock → unload.
- [ ] Map the parties: dispatcher, driver, SetuHaul coordinator, warehouse coordinator,
      customer (destination).
- [ ] Define the exact scope to solve. Decide where AI fits and where it doesn't
      ("don't just do AI with everything").
- [ ] Add any missing tables or columns, as an FDE would with the client's DBA team.
      Document each as a migration (`data/migration_00X_*.sql`).
- [ ] List more exception scenarios beyond the example ("Tire damage near Neemrana,
      ~90 min late, can I get something after 7? I also have another pickup"):
      breakdown, traffic, driver not responding, early arrival, back-to-back pickups,
      and so on.

## 2. Scheduling logic (the core deliverable)
- [ ] Design a deterministic rescheduling algorithm that finds the next best feasible
      slot. It must respect the facility's slot windows (they differ per facility),
      dock type (heavy / reefer / standard), the truck's new ETA, and the driver's other
      commitments. Existing pieces: `list_feasible_slots`, `hold_slot` and
      `request_appointment` in `app/service.py`.
- [ ] Handle many trucks competing for the same facility or dock. Look at
      operations-research approaches (interval scheduling, CP-SAT/OR-Tools, or a greedy
      method with a scoring function).
- [ ] Build it "manual first": a tool that gives the coordinator more power, then wrap
      it in the agent.
- [ ] Priority and urgency handling: e.g. an urgent load needs a 5 pm slot that our
      own truck already holds, so the agent asks the coordinator to swap.

## 3. Agent behaviour
- [ ] **Deterministic language detection.** Use Unicode script ranges or regex
      (Devanagari, Tamil, Telugu, Kannada, Malayalam, and romanised Hindi heuristics),
      not the LLM on every turn. Right now `app/agent.py` (lines 25–29) asks the LLM to
      ask the driver for their language. Replace that with a detector, and reply in the
      driver's language (Hindi or South Indian languages).
- [ ] Proactive live updates: detect a slot that is likely to be missed, message the
      driver, ask what happened, and offer a new slot.
- [ ] Human in the loop: escalate to a coordinator when the agent can't resolve a case
      or it is urgent (`escalate()` exists; define the triggers).
- [ ] Keep every side effect behind the service layer. This is already the design; keep it.

## 4. Auth and sessions (from the Cognito part of the session)
- [ ] Create a Cognito user pool: traditional web app, email sign-in, self-registration
      on. On the app client, enable "Sign in with username and password"
      (ALLOW_USER_PASSWORD_AUTH). Forgetting that setting broke the live demo.
- [ ] Add these to `.env`: `COGNITO_REGION`, `COGNITO_USER_POOL_ID`, `COGNITO_CLIENT_ID`,
      `COGNITO_CLIENT_SECRET`, plus `REDIS_URL` and `AWS_PROFILE`.
- [ ] Implement `authentication.py`: verify the Cognito JWT against the pool's JWKS
      (signature, issuer, expiry, client/audience, token_use), and return `sub` as the
      customer ID.
- [ ] Implement the sign-up, confirm/resend-code, sign-in and get-login flows. Compute
      `SECRET_HASH` as HMAC-SHA256(client_secret, username + client_id), base64-encoded.
- [ ] Implement `sessions.py`: map customer ID to session ID in Redis, with a TTL.
- [ ] Implement `history.py`: `load_history` / `save_history`, storing JSON in Redis by
      session ID. History currently lives in SQLite `chat_messages`; decide whether to
      move it.
- [ ] Request flow: front end → `api.py` (verify token → session → load history) →
      agent → save history. Keep auth in the backend. The class demo skipped this layer
      and had to push the Cognito config into AgentCore.
- [ ] Replace "type your driver ID" identification in `app/static/index.html` with
      authenticated identity (Cognito, or at least OTP).
- [ ] If deploying on AgentCore: set the Cognito env vars on the runtime as well.

## 5. Production layers (bare minimum the instructor listed)
- [ ] API protection: rate limiting, retries with backoff, and a token budget. The
      instructor suggested Cloudflare or an API gateway.
- [ ] PII protection: scrub driver phone numbers and other PII from prompts and logs
      (look at Presidio).
- [ ] Database protection: row-level security, so a driver can only reach their own
      shipments. Consider Neon or Supabase over SQLite for the project.
- [ ] Model routing for cost: a cheap model for simple turns, a strong model for
      rescheduling (look at LiteLLM).
- [ ] Guardrails: no unauthorised approvals and no access to other drivers' data.
- [ ] Observability: OpenTelemetry traces for tool calls and latency.

## 6. Evaluation
- [ ] Build an eval set of driver messages (multilingual, edge cases) with the expected
      tool calls and outcomes.
- [ ] Measure slot-assignment quality against a baseline (e.g. minutes of delay saved,
      missed-slot rate, number of escalations).
- [ ] Extend `tests/` with tests for scheduling-algorithm edge cases and the language
      detector.

## 7. Admin
- [ ] Confirm the group members and the submission deadline with the program team.
- [ ] Get the instructor's Cognito setup document and the updated `kiosk_runtime.zip`.
- [ ] Clear backlog sessions before the RAG module.
