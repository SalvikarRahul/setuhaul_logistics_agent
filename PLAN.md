I've read the whole project and written the plan to [PLAN.md](PLAN.md). The file has the phase-by-phase code changes and a step-by-step AWS guide. I haven't changed any app code yet.

## What I found in the project
- **The core is in good shape.** All database writes go through [service.py](app/service.py) in transactions, holds expire, double-booking is guarded by database indexes, and there are concurrency tests.
- **There's no real identity.** Whoever calls `/chat` picks the `driver_id`, and so does `/chat/history/{driver_id}`.
- **There's an authorization gap that login alone won't fix.** `call_tool` trusts any `shipment_id` the LLM passes ([tools_schema.py:187](app/tools_schema.py#L187)). So a driver could get the bot to read or rebook someone else's shipment. Phase 1 adds an ownership check for every tool call.
- **Your `kiosk` AWS user has no Cognito permissions.** I got `AccessDeniedException` when I tried to list user pools. The app won't need AWS keys at runtime; only the one-time script that creates driver accounts does.

## The plan
| Phase | What |
|---|---|
| 0 | Replace the leaked OpenRouter key, add `.gitignore`, untrack `.env` |
| 1 | **Cognito login**, the ownership check on tool calls, a login screen, and tests |
| 2 | Language detection with fixed rules for Hindi, Tamil, Telugu and others, plus romanised Hindi |
| 3 | Slot scoring, assigning slots across several trucks, priority swaps a coordinator approves |
| 4 | Rate limiting, keeping personal data out of logs and prompts, cheaper models for simple messages, logging |
| 5 | Test set of driver messages, plus metrics on slot choices |

**Phase 1 differs from the class demo in four ways:**
- **No public sign-up.** Ops creates an account for each driver and tags it with a `custom:driver_id` that can't be changed. Otherwise anyone could sign up and claim to be DRV001.
- **Phone number and password login,** since every driver already has a unique phone in the database.
- **The FastAPI backend talks to Cognito,** so the client secret never reaches the browser.
- **Login tokens are kept in httpOnly cookies,** which page scripts can't read.

## What you need to do in AWS now
Full details are in the "AWS Setup Guide" section of PLAN.md. In short, in `ap-southeast-2` using your admin login:
1. **Create the user pool.** In Cognito, choose Create user pool, then Traditional web application. Name it `setuhaul-driver-app`, set sign-in to **Phone number**, and leave **self-registration off**.
2. **Add the driver ID attribute.** Under Sign-up, then Custom attributes, add `driver_id` as a String and make it **not mutable**.
3. **Set up the app client.** Enable **ALLOW_USER_PASSWORD_AUTH** and **ALLOW_REFRESH_TOKEN_AUTH**. Under Attribute permissions, untick **Write** for `custom:driver_id`.
4. **Copy four values into `.env`:** `COGNITO_REGION`, `COGNITO_USER_POOL_ID`, `COGNITO_CLIENT_ID` and `COGNITO_CLIENT_SECRET`.
5. **Choose how to create the driver accounts:** use your `Rahul` admin profile, or attach the small IAM policy in PLAN.md to `kisko_user_2`.

Don't paste the client secret into this chat. Just put it in `.env`.

## Before I start writing code
1. **Redis:** I'd leave it out, since chat history already lives in SQLite keyed by driver. If your course grades Redis use, I'll add it as a history cache. Which do you want?
2. **Login identifier:** phone only, or phone plus email so you can test with your own inbox?
3. **Order of work:** shall I do Phase 0 and the Phase 1 code now, while you set up the pool? Once your `.env` values are in, we'd only need to run the account-creation script and do the smoke test.