# TODO — SetuHaul Logistics Agent

Source: class session recordings in `Audio/` (`vtt1.rtf`, `vtt2.rtf`, the same
session; vtt2 has speaker names). The session covered (1) user auth with Amazon
Cognito and (2) the brief for Project 2, the SetuHaul driver-exception agent.

Legend: `[x]` done · `[~]` done differently (see note) · `[ ]` open.
Status updated 2026-11-28.

## 0. Urgent: security
- [x] **Rotate the OpenRouter API key.** The key in `.env` differs from the one in commit `f0c3745`.
- [x] Add a `.gitignore` and run `git rm --cached .env`. Add a `.env.example`.
- [ ] Optional: remove `.env` from git history (`git filter-repo`), then force-push.
      The old key is rotated, so this is now low priority.

## 1. Understand the problem (FDE discovery)
- [ ] Read the project document and ER diagram the team will share, then map them to
      the tables in `data/setuhaul_freight_operations.db`.
- [ ] Write down the baseline numbers for the case: 280–360 loads a day; 6 facilities
      with 32 dock doors; 190–240 appointments a day; 15–25 driver exceptions a day;
      5 coordinators per shift. The seed DB has only 2 facilities and 9 docks.
- [ ] Map the journey (planned → assigned → booked → travel → gate/yard → dock → unload)
      and the parties (dispatcher, driver, SetuHaul coordinator, warehouse coordinator,
      customer).
- [~] Define the exact scope and where AI fits. Implemented split: the LLM only handles
      conversation; scheduling, language detection, escalation triggers, PII and authz
      are all deterministic code. Still worth writing up as a one-pager for the submission.
- [x] Add missing tables/columns as migrations:
      `data/migration_002_language_proposals_notifications.sql` adds
      `chat_threads.preferred_language`, `appointments.continuation_slot_id`,
      `reschedule_proposals` and `proactive_notifications`. They are applied
      automatically by `app/migrations.py`.
- [x] List more exception scenarios: 30 are in `evals/driver_messages.jsonl` (delays in
      9 languages, early arrival, multi-shipment, next-pickup constraint, safety, theft,
      human request, prompt injection, PII).

## 2. Scheduling logic (the core deliverable): `app/scheduler.py`
- [x] Deterministic rescheduling: `rank_slots()` scores every feasible slot. It enforces
      facility hours, `LAST_NEW_START_TIME`, dock type, refrigeration, weight,
      `HEAVY_DOCK_REQUIRED_KG`, dock breakdown/maintenance events, holds, the truck's ETA,
      the driver's "finish by" time, and the driver's next shipment.
- [x] **Found and fixed:** 75–90-minute unloads could never be rebooked into 60-minute
      slots. Long unloads now take two back-to-back slots on the same dock.
- [x] Booking now validates compatibility. It previously accepted any slot, including
      BLOCKED ones or slots at the wrong facility.
- [x] Many trucks competing: `plan_facility()` uses a greedy assignment (priority, then
      ETA, then best score). `baseline_plan()` is the first-come-first-served comparison.
- [x] Manual first: the coordinator console (`/ops.html`) uses the same engine. The agent
      reaches it through `list_feasible_slots`.
- [x] Priority swaps: `find_swap()` plus `reschedule_proposals`. The agent or a
      coordinator proposes, and only a coordinator approves. Approval moves both trucks in
      one transaction and messages both drivers.
- [ ] Optional: try OR-Tools CP-SAT. The greedy plan is never optimal-guaranteed and is
      worse than FCFS in a few percent of tight-capacity scenarios (see the eval).

## 3. Agent behaviour
- [x] **Deterministic language detection** (`app/lang.py`): Unicode scripts for Hindi,
      Marathi, Bengali, Punjabi, Gujarati, Odia, Tamil, Telugu, Kannada and Malayalam,
      plus a romanised-Hindi lexicon. The language is sticky per thread, and the LLM's
      "which language?" opening is removed.
- [x] Proactive updates: `find_at_risk()` detects late ETAs, dock outages and no-show
      risk. "Message driver" in the console posts a templated message in the thread's
      language, once per appointment. The driver page polls every 15 s to show it.
- [x] Human in the loop (`app/policy.py`):
      - Safety and "talk to a human" messages get a fixed reply and an escalation, with
        no LLM call.
      - Three tool failures in a turn escalate.
      - A CRITICAL load with no slot escalates.
      - The token budget and the iteration limit escalate.
      - Swaps need approval.
- [x] Every side effect stays behind the service layer. `driver_exceptions` is now filled
      in from ETA reports.

## 4. Auth and sessions
- [~] Cognito user pool: phone-number sign-in with self-registration **off**, because ops
      provisions drivers. The instructor's demo enabled self-sign-up.
- [x] Cognito settings in `.env` (`REDIS_URL` and `AWS_PROFILE` aren't needed by the app).
- [x] `app/auth.py` verifies the ID token against the JWKS (signature, issuer, audience,
      expiry, `token_use`). Identity is `custom:driver_id`, not `sub`.
- [~] Sign-in, new-password challenge, refresh and logout are built; sign-up and confirm
      codes aren't needed, because there's no self-sign-up.
- [~] `sessions.py` / `history.py` with Redis: not used. History stays in SQLite, keyed by
      the verified driver. See PLAN.md, "No Redis".
- [x] Request flow: the backend verifies the token, so there is no Cognito config in an
      agent runtime.
- [x] The "type your driver ID" prompt is replaced by Cognito sign-in.
- [x] Coordinator accounts: the Cognito `coordinators` group, `scripts/provision_coordinator.py`.
- [ ] Not applicable unless you deploy on AgentCore.

## 5. Production layers
- [x] API protection:
      - rate limits on login (per IP and per number) and on chat (per driver);
      - a 2,000-character message cap;
      - SDK retries with exponential backoff;
      - `max_tokens` per call and a per-turn token budget.
- [ ] Put Cloudflare or an API gateway in front for edge rate limiting. The in-app
      limiter is per process.
- [x] PII (`app/pii.py`): phone numbers, emails, licence and ID numbers are redacted from
      driver text before it reaches the LLM. Logs also redact vehicle registrations.
- [~] Database protection: row-level security isn't available in SQLite. A per-driver
      ownership check on every tool call does the same job.
- [ ] Optional: move to Neon or Supabase Postgres with real row-level security.
- [x] Model routing: `OPENROUTER_MODEL_FAST` handles pure small talk, and everything else
      uses `OPENROUTER_MODEL`.
- [x] Guardrails: there's no cross-driver data access, booking needs explicit confirmation
      (prompt), and swaps can't be approved by the agent.
- [~] Observability: one structured JSON line per turn (`app/obs.py`) with tools,
      latency, tokens, model, language and trigger.
- [ ] OpenTelemetry export.

## 6. Evaluation
- [x] Eval set: `evals/driver_messages.jsonl` (30 scenarios) and `evals/run_agent_eval.py`.
      It has an offline deterministic mode and a `--live` mode with the real LLM.
- [x] Slot-assignment quality: `evals/scheduler_eval.py` compares the plan with FCFS over
      random delay scenarios, with an optional `--capacity-cut`.
- [x] Tests: 95 in total, covering scheduler edge cases, the language detector, policy,
      PII, the agent loop with a fake LLM, the coordinator API, auth and concurrency.
- [ ] Run the full `--live` eval before submission (costs tokens) and paste the results
      into the write-up.

## 7. Admin
- [ ] Confirm the group members and the submission deadline with the program team.
- [ ] Get the instructor's Cognito setup document and the updated `kiosk_runtime.zip`.
- [ ] Clear backlog sessions before the RAG module.
